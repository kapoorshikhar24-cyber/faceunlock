import cv2
import mediapipe as mp
from mediapipe.tasks import python
from mediapipe.tasks.python import vision
import customtkinter as ctk
import time
import threading
import platform
import ctypes
import json
import os
import sys
import urllib.request
import numpy as np
from PIL import Image, ImageTk, ImageDraw
import pystray
from pystray import MenuItem as item

# ── Configuration & Constants ────────────────────────────────────────────────
APP_NAME = "FaceGuard"
VERSION = "2.1.0"
CONFIG_FILE = "face_guard_config.json"
TRAINING_DATA = "face_model.xml"

# Deep Space Palette
COLORS = {
    "bg": "#0B0F19",
    "card": "#161B22",
    "accent": "#00F5FF",  # Cyan
    "warn": "#FFB800",    # Amber
    "critical": "#FF3B3B", # Red
    "text": "#E6EDF3",
    "text_dim": "#8B949E"
}

# ── Platform-specific screen lock ────────────────────────────────────────────
OS = platform.system()

def lock_screen():
    """Lock the workstation based on the OS."""
    try:
        if OS == "Windows":
            ctypes.windll.user32.LockWorkStation()
        elif OS == "Darwin":  # macOS
            import subprocess
            subprocess.run(["/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession", "-suspend"])
        elif OS == "Linux":
            import subprocess
            for cmd in (["loginctl", "lock-session"], ["xdg-screensaver", "lock"]):
                try:
                    subprocess.run(cmd, check=True)
                    break
                except: continue
    except Exception as e:
        print(f"Error locking screen: {e}")

# ── Face Detection Engine ────────────────────────────────────────────────────
class FaceEngine:
    def __init__(self):
        self.model_path = "face_detector.tflite"
        self.download_model_if_missing()
        
        self.detector = None
        self.reconfigure(0.5) # Initial config
        
        # Face Recognizer (OpenCV LBPH)
        self.recognizer = cv2.face.LBPHFaceRecognizer_create()
        self.is_trained = False
        self.load_training_data()

        self.cap = None
        self.is_running = False

    def load_training_data(self):
        if os.path.exists(TRAINING_DATA):
            try:
                self.recognizer.read(TRAINING_DATA)
                self.is_trained = True
            except: self.is_trained = False

    def reconfigure(self, confidence):
        """Reconfigure the detector with new confidence levels."""
        if self.detector:
            self.detector.close()
        
        base_options = python.BaseOptions(model_asset_path=self.model_path)
        options = vision.FaceDetectorOptions(
            base_options=base_options, 
            running_mode=vision.RunningMode.VIDEO,
            min_detection_confidence=confidence
        )
        self.detector = vision.FaceDetector.create_from_options(options)

    def train_face(self, face_images):
        """Train the recognizer with a list of gray face images."""
        if not face_images: return False
        labels = [1] * len(face_images) # Label 1 for the authorized user
        self.recognizer.train(face_images, np.array(labels))
        self.recognizer.save(TRAINING_DATA)
        self.is_trained = True
        return True

    def download_model_if_missing(self):
        if not os.path.exists(self.model_path):
            print(f"Downloading MediaPipe model to {self.model_path}...")
            url = "https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
            try:
                urllib.request.urlretrieve(url, self.model_path)
                print("Download complete.")
            except Exception as e:
                print(f"Failed to download model: {e}")

    def start(self, camera_index=0):
        self.cap = cv2.VideoCapture(camera_index)
        self.is_running = True

    def stop(self):
        self.is_running = False
        if self.cap:
            self.cap.release()
            self.cap = None

    def get_frame(self):
        if not self.cap or not self.is_running:
            return None, False, []
        
        success, image = self.cap.read()
        if not success:
            return None, False, []

        # Convert the BGR image to RGB
        image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=image_rgb)

        # Perform detection (using VIDEO mode timestamp)
        timestamp_ms = int(time.time() * 1000)
        detection_result = self.detector.detect_for_video(mp_image, timestamp_ms)
        num_faces = len(detection_result.detections)
        
        # Get bounding boxes and recognized labels
        boxes = []
        is_authorized = True
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

        for detection in detection_result.detections:
            bbox = detection.bounding_box
            bx, by, bw, bh = int(bbox.origin_x), int(bbox.origin_y), int(bbox.width), int(bbox.height)
            boxes.append((bx, by, bw, bh))
            
            # Simple identity check if trained
            if self.is_trained:
                # Ensure coordinates are within bounds
                bx, by = max(0, bx), max(0, by)
                bw, bh = min(bw, image.shape[1]-bx), min(bh, image.shape[0]-by)
                if bw > 0 and bh > 0:
                    face_roi = gray[by:by+bh, bx:bx+bw]
                    label, confidence = self.recognizer.predict(face_roi)
                    # Label 1 is authorized. Confidence < 80 is usually a good match for LBPH
                    if label != 1 or confidence > 85:
                        is_authorized = False
        
        return image, num_faces, boxes, is_authorized

# ── Main Application UI ──────────────────────────────────────────────────────
class FaceGuardApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title(APP_NAME)
        self.geometry("900x600")
        self.configure(fg_color=COLORS["bg"])
        
        # Load Config
        self.load_config()

        # State
        self.engine = FaceEngine()
        self.monitoring = False
        self.last_seen = time.time()
        self.locked_state = False
        self.tray_icon = None

        # Setup UI
        self.setup_ui()
        
        # Start background thread
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.detection_loop, daemon=True)
        self.thread.start()

        self.protocol("WM_DELETE_WINDOW", self.minimize_to_tray)

    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r") as f:
                    self.config = json.load(f)
            except:
                self.config = {"grace_period": 5, "auto_start": False, "show_preview": True}
        else:
            self.config = {"grace_period": 5, "auto_start": False, "show_preview": True}

    def save_config(self, *args):
        self.config["grace_period"] = int(self.grace_slider.get())
        self.config["show_preview"] = self.preview_switch.get()
        self.config["privacy_mode"] = self.privacy_switch.get()
        self.config["identity_only"] = self.identity_switch.get()
        with open(CONFIG_FILE, "w") as f:
            json.dump(self.config, f)

    def enroll_face(self):
        """Capture 30 frames of the user's face for training."""
        if not self.monitoring:
            self.toggle_monitoring()
        
        self.status_label.configure(text="LOOK AT CAMERA...", text_color=COLORS["warn"])
        
        def capture_task():
            faces = []
            count = 0
            while count < 30:
                frame, num_faces, boxes, _ = self.engine.get_frame()
                if num_faces == 1:
                    bx, by, bw, bh = boxes[0]
                    bx, by = max(0, bx), max(0, by)
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    faces.append(gray[by:by+bh, bx:bx+bw])
                    count += 1
                    self.after(0, lambda c=count: self.status_label.configure(text=f"LEARNING... {c*3}%"))
                time.sleep(0.1)
            
            if self.engine.train_face(faces):
                self.after(0, lambda: self.status_label.configure(text="FACE LEARNED!", text_color=COLORS["accent"]))
            else:
                self.after(0, lambda: self.status_label.configure(text="LEARNING FAILED", text_color=COLORS["critical"]))

        threading.Thread(target=capture_task, daemon=True).start()

    def setup_ui(self):
        # Grid Layout
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # ── Sidebar ──────────────────────────────────────────────────────────
        self.sidebar = ctk.CTkFrame(self, width=250, corner_radius=0, fg_color=COLORS["card"])
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        
        self.logo_label = ctk.CTkLabel(self.sidebar, text="🛡️ FACEGUARD", font=ctk.CTkFont(size=24, weight="bold"), text_color=COLORS["accent"])
        self.logo_label.pack(pady=(30, 10))
        
        self.version_label = ctk.CTkLabel(self.sidebar, text=f"v{VERSION}", font=ctk.CTkFont(size=12), text_color=COLORS["text_dim"])
        self.version_label.pack(pady=(0, 30))

        # Controls
        self.grace_label = ctk.CTkLabel(self.sidebar, text=f"Grace Period: {self.config['grace_period']}s", text_color=COLORS["text"])
        self.grace_label.pack(padx=20, pady=(10, 0), anchor="w")
        
        self.grace_slider = ctk.CTkSlider(self.sidebar, from_=1, to=60, number_of_steps=59, 
                                          button_color=COLORS["accent"], button_hover_color="#00C7D1",
                                          command=self.update_grace)
        self.grace_slider.set(self.config["grace_period"])
        self.grace_slider.pack(padx=20, pady=10, fill="x")

        self.sens_label = ctk.CTkLabel(self.sidebar, text=f"Sensitivity: {int(self.config.get('sensitivity', 0.5)*100)}%", text_color=COLORS["text"])
        self.sens_label.pack(padx=20, pady=(10, 0), anchor="w")
        
        self.sens_slider = ctk.CTkSlider(self.sidebar, from_=0.1, to=0.9, number_of_steps=8, 
                                         button_color=COLORS["accent"], button_hover_color="#00C7D1",
                                         command=self.update_sensitivity)
        self.sens_slider.set(self.config.get("sensitivity", 0.5))
        self.sens_slider.pack(padx=20, pady=10, fill="x")

        self.preview_switch = ctk.CTkSwitch(self.sidebar, text="Show Live Preview", text_color=COLORS["text"],
                                            progress_color=COLORS["accent"], command=self.toggle_preview)
        if self.config.get("show_preview", True): self.preview_switch.select()
        self.preview_switch.pack(padx=20, pady=20, anchor="w")

        self.privacy_switch = ctk.CTkSwitch(self.sidebar, text="Privacy Mode (Multi-face)", text_color=COLORS["text"],
                                            progress_color=COLORS["accent"], command=self.save_config)
        if self.config.get("privacy_mode", False): self.privacy_switch.select()
        self.privacy_switch.pack(padx=20, pady=(0, 20), anchor="w")

        self.identity_switch = ctk.CTkSwitch(self.sidebar, text="Authorized Only", text_color=COLORS["text"],
                                             progress_color=COLORS["accent"], command=self.save_config)
        if self.config.get("identity_only", False): self.identity_switch.select()
        self.identity_switch.pack(padx=20, pady=(0, 20), anchor="w")

        self.enroll_btn = ctk.CTkButton(self.sidebar, text="LEARN MY FACE", fg_color="transparent", 
                                        border_width=2, border_color=COLORS["accent"], text_color=COLORS["accent"],
                                        hover_color=COLORS["accent"], command=self.enroll_face)
        self.enroll_btn.pack(padx=20, pady=(0, 20), fill="x")

        self.start_btn = ctk.CTkButton(self.sidebar, text="START MONITORING", font=ctk.CTkFont(weight="bold"),
                                       fg_color=COLORS["accent"], text_color=COLORS["bg"], 
                                       hover_color="#00C7D1", command=self.toggle_monitoring)
        self.start_btn.pack(padx=20, pady=(50, 10), fill="x")

        # ── Main Content ─────────────────────────────────────────────────────
        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.grid(row=0, column=1, sticky="nsew", padx=30, pady=30)

        # Status Panel
        self.status_card = ctk.CTkFrame(self.main_container, fg_color=COLORS["card"], height=100)
        self.status_card.pack(fill="x", pady=(0, 20))
        
        self.status_label = ctk.CTkLabel(self.status_card, text="SYSTEM INACTIVE", font=ctk.CTkFont(size=32, weight="bold"), text_color=COLORS["text_dim"])
        self.status_label.place(relx=0.5, rely=0.5, anchor="center")

        # Camera Preview
        self.video_frame = ctk.CTkFrame(self.main_container, fg_color="black", corner_radius=15)
        self.video_frame.pack(expand=True, fill="both")
        
        self.video_label = ctk.CTkLabel(self.video_frame, text="CAMERA FEED DISABLED")
        self.video_label.place(relx=0.5, rely=0.5, anchor="center")

    def update_sensitivity(self, value):
        self.config["sensitivity"] = float(value)
        self.sens_label.configure(text=f"Sensitivity: {int(value*100)}%")
        self.engine.reconfigure(self.config["sensitivity"])
        self.save_config()

    def update_grace(self, value):
        self.config["grace_period"] = int(value)
        self.grace_label.configure(text=f"Grace Period: {self.config['grace_period']}s")
        self.save_config()

    def toggle_preview(self):
        self.config["show_preview"] = self.preview_switch.get()
        self.save_config()
        if not self.config["show_preview"]:
            self.video_label.configure(image="", text="CAMERA FEED DISABLED")

    def toggle_monitoring(self):
        if not self.monitoring:
            self.monitoring = True
            self.engine.start()
            self.start_btn.configure(text="STOP MONITORING", fg_color=COLORS["critical"], hover_color="#D32F2F")
            self.last_seen = time.time()
        else:
            self.monitoring = False
            self.engine.stop()
            self.start_btn.configure(text="START MONITORING", fg_color=COLORS["accent"], hover_color="#00C7D1")
            self.status_label.configure(text="SYSTEM INACTIVE", text_color=COLORS["text_dim"])

    def detection_loop(self):
        # Constants for preventing sleep
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_DISPLAY_REQUIRED = 0x00000002

        while not self.stop_event.is_set():
            if self.monitoring:
                frame, num_faces, boxes, is_authorized = self.engine.get_frame()
                
                now = time.time()
                face_detected = num_faces > 0
                violation = False
                msg = "🛡️ SECURE"
                color = COLORS["accent"]

                # Privacy Mode: Lock if > 1 face
                if self.config.get("privacy_mode", False) and num_faces > 1:
                    violation = True
                    msg = "🚨 INTRUDER DETECTED!"
                    color = COLORS["critical"]
                
                # Identity Lock: Lock if unauthorized face
                elif self.config.get("identity_only", False) and not is_authorized:
                    violation = True
                    msg = "🚫 UNKNOWN USER!"
                    color = COLORS["critical"]

                if face_detected and not violation:
                    self.last_seen = now
                    self.locked_state = False
                    self.after(0, lambda m=msg, c=color: self.status_label.configure(text=m, text_color=c))
                    
                    if OS == "Windows":
                        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
                else:
                    elapsed = now - self.last_seen
                    # If violation, lock immediately (grace period = 0)
                    effective_grace = 0 if violation else self.config["grace_period"]
                    remaining = max(0, effective_grace - elapsed)
                    
                    if remaining > 0:
                        self.after(0, lambda r=remaining: self.status_label.configure(
                            text=f"⚠️ NO FACE - LOCKING IN {r:.1f}s", text_color=COLORS["warn"]))
                    else:
                        if not self.locked_state:
                            label_text = msg if violation else "🔒 LOCKING..."
                            self.after(0, lambda l=label_text, c=COLORS["critical"]: self.status_label.configure(text=l, text_color=c))
                            lock_screen()
                            self.locked_state = True
                            if OS == "Windows":
                                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)

                if frame is not None and self.config["show_preview"]:
                    # Draw bounding boxes (Red for violation, Green for secure)
                    draw_color = (0, 0, 255) if violation else (0, 255, 0)
                    for (x, y, w, h) in boxes:
                        cv2.rectangle(frame, (x, y), (x + w, y + h), draw_color, 2)
                    
                    # Process frame for UI
                    frame = cv2.flip(frame, 1)
                    frame = cv2.resize(frame, (640, 360))
                    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    img_tk = ImageTk.PhotoImage(image=img)
                    self.after(0, lambda i=img_tk: self.video_label.configure(image=i, text=""))
            
            time.sleep(0.05)

    def create_tray_icon(self):
        # Create a simple icon
        icon_size = (64, 64)
        image = Image.new("RGBA", icon_size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((4, 4, 60, 60), fill=COLORS["accent"], outline="white")
        draw.text((15, 15), "FG", fill="black", font=None) # Simplified for now

        menu = (item('Show', self.show_window), item('Exit', self.quit_app))
        self.tray_icon = pystray.Icon(APP_NAME, image, APP_NAME, menu)
        self.tray_icon.run()

    def minimize_to_tray(self):
        self.withdraw()
        if not self.tray_icon:
            threading.Thread(target=self.create_tray_icon, daemon=True).start()

    def show_window(self):
        if self.tray_icon:
            self.tray_icon.stop()
            self.tray_icon = None
        self.after(0, self.deiconify)

    def quit_app(self):
        self.stop_event.set()
        self.monitoring = False
        self.engine.stop()
        if self.tray_icon:
            self.tray_icon.stop()
        self.destroy()
        sys.exit()

if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    app = FaceGuardApp()
    app.mainloop()
