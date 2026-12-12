const el = (id) => document.getElementById(id);

let currentMonitoring = false;
let streamAttached = false;
let wizardStreamAttached = false;
let disconnectStrikes = 0;
let closingWindow = false;
let wasEnrolling = false;
let wizardTargetProfileId = null;
let wizardAppendMode = false;
let cachedProfiles = [];

const _THEME_COLOR_MAP = {
  "#00f5ff": "var(--accent)",
  "#ffb800": "var(--warn)",
  "#10b981": "var(--emerald)",
  "#ff3b3b": "var(--critical)",
  "#8b949e": "var(--text-dim)",
};

function themeColor(raw, fallback = "var(--accent)") {
  if (!raw) return fallback;
  return _THEME_COLOR_MAP[String(raw).trim().toLowerCase()] || raw;
}

function applyTheme(theme) {
  const clean = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", clean);
  try {
    localStorage.setItem("fg_theme", clean);
  } catch (_) {}
  document.querySelectorAll("#themeSeg button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.theme === clean);
  });
}

function closeOnBackendExit() {
  if (closingWindow) return;
  closingWindow = true;
  attachStream(false);
  try {
    window.open("", "_self");
    window.close();
  } catch (_) {}
  document.body.innerHTML =
    '<div style="display:flex;height:100vh;align-items:center;justify-content:center;flex-direction:column;gap:10px;background:var(--bg);color:var(--text);font-family:Segoe UI,sans-serif;">' +
    '<h2 style="color:var(--accent);">FaceGuard Backend Closed</h2>' +
    '<p style="color:var(--text-dim);font-size:13px;">The service has stopped. You may close this tab.</p></div>';
}

const fgToken = document.querySelector('meta[name="fg-token"]')?.content || "";

async function apiGet(url) {
  const res = await fetch(url, { cache: "no-store" });
  return res.json();
}

async function apiPost(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(fgToken ? { "X-FaceGuard-Token": fgToken } : {}),
    },
    body: JSON.stringify(body),
  });
  return res.json();
}

function attachWizardStream(enable) {
  const img = el("wizardStream");
  if (!img) return;
  if (enable && !wizardStreamAttached) {
    img.src = `/video_feed?t=${Date.now()}`;
    wizardStreamAttached = true;
  } else if (!enable && wizardStreamAttached) {
    img.removeAttribute("src");
    wizardStreamAttached = false;
  }
}

function openRegisterWizard({
  profileId = null,
  defaultName = "Owner",
  defaultWinAccount = "",
  append = false,
  isFirstRun = false,
  angleChoice = "all",
} = {}) {
  wizardTargetProfileId = profileId;
  wizardAppendMode = append;
  el("regSetupErr").textContent = "";
  el("regNameInput").value = defaultName;
  if (el("regWinAccountInput")) el("regWinAccountInput").value = defaultWinAccount || "";
  el("regPinInput").value = "";
  el("regAnglesSelect").value = angleChoice;
  el("wizardTitle").textContent = isFirstRun
    ? "👋 Welcome! Create Your FaceGuard Profile"
    : append
      ? "➕ Add Angle(s) to Profile"
      : "👤 Register User Profile (All Angles)";
  el("wizardSetupStep").style.display = "flex";
  el("wizardCaptureStep").style.display = "none";
  el("skipRegBtn").textContent = isFirstRun ? "SKIP FOR NOW" : "CANCEL";
  el("registerWizardModal").classList.add("open");
  el("regNameInput").focus();
}

function closeRegisterWizard() {
  attachWizardStream(false);
  el("registerWizardModal").classList.remove("open");
}

function renderEnrollmentProgress(enr) {
  if (!enr) return;
  const done = new Set(enr.completed_angles || []);
  const targetStages = new Set(enr.stages || []);
  const cur = enr.current_stage;
  document.querySelectorAll("#anglePills .angle-pill").forEach((pill) => {
    const a = pill.dataset.angle;
    pill.style.display = targetStages.size === 0 || targetStages.has(a) ? "" : "none";
    pill.classList.toggle("done", done.has(a));
    pill.classList.toggle("active", !done.has(a) && a === cur);
  });
  el("regProgressBar").style.width = `${enr.progress_pct || 0}%`;
  el("regHintText").textContent = enr.error || enr.hint || "Hold steady...";
}

async function refreshProfiles() {
  try {
    const data = await apiGet("/api/profiles");
    cachedProfiles = data.profiles || [];
    const container = el("profilesList");
    if (cachedProfiles.length === 0) {
      container.innerHTML = '<div class="profile-empty">No user profile registered yet.</div>';
      return;
    }
    container.innerHTML = "";
    cachedProfiles.forEach((p) => {
      const card = document.createElement("div");
      card.className = "profile-item";

      const avatar = document.createElement("img");
      avatar.className = "profile-avatar";
      avatar.alt = p.name;
      if (p.avatar_url) {
        avatar.src = `${p.avatar_url}?t=${encodeURIComponent(p.created_at || "")}`;
      }
      card.appendChild(avatar);

      const meta = document.createElement("div");
      meta.className = "profile-meta";
      const nm = document.createElement("div");
      nm.className = "profile-name";
      nm.textContent = `${p.name}${p.active ? "" : " (Disabled)"}`;
      const sub = document.createElement("div");
      sub.className = "profile-sub";
      const winTag = p.windows_account ? ` • Win:${p.windows_account}` : "";
      sub.textContent = `${p.role} • ${(p.angles || []).length}/5 angles • ${p.samples_count} samples${winTag}`;
      meta.appendChild(nm);
      meta.appendChild(sub);
      card.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "profile-actions";

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "icon-btn";
      toggleBtn.title = p.active ? "Disable profile" : "Enable profile";
      toggleBtn.textContent = p.active ? "ON" : "OFF";
      toggleBtn.addEventListener("click", async () => {
        await apiPost("/api/profiles/toggle", { id: p.id, active: !p.active });
        await refreshProfiles();
        refreshStatus();
      });

      const rescanBtn = document.createElement("button");
      rescanBtn.type = "button";
      rescanBtn.className = "icon-btn";
      rescanBtn.title = "Re-register all 5 angles";
      rescanBtn.textContent = "📸";
      rescanBtn.addEventListener("click", () => {
        openRegisterWizard({
          profileId: p.id,
          defaultName: p.name,
          defaultWinAccount: p.windows_account || "",
          append: false,
        });
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn del";
      delBtn.title = "Delete profile";
      delBtn.textContent = "✕";
      delBtn.addEventListener("click", async () => {
        await apiPost("/api/profiles/delete", { id: p.id });
        await refreshProfiles();
        refreshStatus();
      });

      actions.appendChild(toggleBtn);
      actions.appendChild(rescanBtn);
      actions.appendChild(delBtn);
      card.appendChild(actions);
      container.appendChild(card);
    });
  } catch (_) {}
}

function attachStream(enable) {
  const img = el("videoStream");
  const placeholder = el("videoPlaceholder");
  if (enable && !streamAttached) {
    img.src = `/video_feed?t=${Date.now()}`;
    img.classList.add("visible");
    placeholder.style.display = "none";
    streamAttached = true;
  } else if (!enable && streamAttached) {
    img.removeAttribute("src");
    img.classList.remove("visible");
    placeholder.style.display = "block";
    streamAttached = false;
  }
}

function applyConfigToControls(cfg) {
  if (!cfg) return;
  applyTheme(cfg.theme || "light");
  document.querySelectorAll("#lockModeSeg button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === cfg.lock_mode);
  });

  el("cameraSelect").value = String(cfg.camera_index ?? 0);
  const resKey = `${cfg.capture_width || 1280}x${cfg.capture_height || 720}`;
  if ([...el("qualitySelect").options].some((o) => o.value === resKey)) {
    el("qualitySelect").value = resKey;
  }

  el("graceSlider").value = cfg.grace_period;
  el("graceVal").textContent = `${cfg.grace_period}s`;

  el("sensSlider").value = cfg.sensitivity;
  el("sensVal").textContent = `${Math.round(cfg.sensitivity * 100)}%`;

  el("threshSlider").value = cfg.match_threshold;
  el("threshVal").textContent = `${Math.round(cfg.match_threshold)}`;

  el("previewSwitch").checked = !!cfg.show_preview;
  el("privacySwitch").checked = !!cfg.privacy_mode;
  el("identitySwitch").checked = !!cfg.identity_only;
  el("lowlightSwitch").checked = !!cfg.enhance_low_light;
  el("livenessSwitch").checked = !!cfg.liveness_check;
  el("eyeTrackingSwitch").checked = cfg.eye_tracking !== false;
  el("gazeLockSwitch").checked = !!cfg.gaze_lock;
  el("logIntruderSwitch").checked = !!cfg.log_intruders;
  el("faceUnlockOpenSwitch").checked = cfg.face_unlock_on_open !== false;
  el("autostartSwitch").checked = !!cfg.auto_start;
}

async function savePartialConfig(patch) {
  await apiPost("/api/config", patch);
}

async function refreshStatus() {
  if (closingWindow) return;
  try {
    const data = await apiGet("/api/status");
    disconnectStrikes = 0;
    if (data.shutting_down) {
      closeOnBackendExit();
      return;
    }
    el("versionLabel").textContent = `v${data.version} • HTML Biometric Shield`;

    const badge = el("profileBadge");
    if (data.is_trained && data.profiles_count > 0) {
      const activeUser = data.matched_user ? ` • Active: ${data.matched_user}` : "";
      badge.textContent = `● ${data.profiles_count} Profile(s) Enrolled${activeUser}`;
      badge.className = "profile-badge enrolled";
      el("angleBtn").disabled = data.enrolling;
    } else if (data.is_trained) {
      badge.textContent = "● Biometric Profile: Enrolled";
      badge.className = "profile-badge enrolled";
      el("angleBtn").disabled = data.enrolling;
    } else {
      badge.textContent = "○ No User Profile — Register Face";
      badge.className = "profile-badge missing";
      el("angleBtn").disabled = true;
    }
    el("learnBtn").disabled = data.enrolling;
    document.querySelectorAll("[data-add-angle]").forEach((b) => {
      b.disabled = data.enrolling;
    });

    if (data.enrolling) {
      wasEnrolling = true;
      el("registerWizardModal").classList.add("open");
      el("wizardSetupStep").style.display = "none";
      el("wizardCaptureStep").style.display = "flex";
      attachWizardStream(true);
      renderEnrollmentProgress(data.enrollment);
    } else if (wasEnrolling) {
      wasEnrolling = false;
      closeRegisterWizard();
      refreshProfiles();
    }

    const st = el("statusText");
    st.textContent = data.status_text;
    st.style.color = themeColor(data.status_color, "var(--text-dim)");
    if (data.config && data.config.theme) {
      applyTheme(data.config.theme);
    }

    currentMonitoring = !!data.monitoring;
    const btn = el("startStopBtn");
    btn.textContent = currentMonitoring ? "STOP MONITORING" : "START MONITORING";
    btn.classList.toggle("stop", currentMonitoring);

    const showPreview = currentMonitoring && data.config && data.config.show_preview;
    if (!currentMonitoring) {
      el("videoPlaceholder").innerHTML = "CAMERA INACTIVE<br>Press <strong>START MONITORING</strong> to begin";
    } else if (!data.config.show_preview) {
      el("videoPlaceholder").textContent = "CAMERA PREVIEW DISABLED";
    }
    attachStream(showPreview);

    el("pillRes").textContent = `RES: ${data.resolution || "--"}`;
    el("pillFps").textContent = `FPS: ${data.fps > 0 ? data.fps.toFixed(0) : "--"}`;
    el("pillLight").textContent = `ISP: ${data.lighting_mode || "--"} (${Math.round(data.brightness || 0)})`;
    const eye = data.eye_tracking || {};
    el("pillEyes").textContent = eye.detected
      ? `EYES: ${eye.gaze} (EAR:${Number(eye.ear || 0).toFixed(2)})`
      : "EYES: --";
    if (el("pillBackend")) {
      el("pillBackend").textContent = `ID: ${data.recognition_backend || "LBPH"}`;
    }
    el("pillMatch").textContent =
      data.match_score !== null && data.match_score !== undefined
        ? `MATCH: ${data.match_score.toFixed(1)}/${Math.round(data.config.match_threshold)}`
        : "MATCH: --";
    const cp = data.credential_provider || {};
    el("pillCp").textContent = cp.hklm_registered
      ? "WIN LOGON: ACTIVE"
      : cp.dll_built
        ? "WIN LOGON: DLL BUILT (Run install_cp.bat)"
        : "WIN LOGON: NOT BUILT";

    const vaultCard = el("winVaultCard");
    const vaultText = el("winVaultText");
    if (vaultCard && vaultText) {
      if (!data.is_windows) {
        vaultCard.style.display = "none";
      } else {
        vaultCard.style.display = "flex";
        const v = cp.vault || {};
        const lines = [];
        if (!cp.hklm_registered) {
          lines.push("CP not registered (run install_cp.bat as Admin)");
        } else if (v.vault_linked === true) {
          lines.push("Vault: Linked for Win+L");
        } else if (v.vault_restricted) {
          lines.push("Vault: Protected (Admin ACL)");
        } else {
          lines.push("Vault: Not linked yet");
        }
        if (v.passwordless_only) {
          lines.push("⚠ Windows Hello-only policy ON (Sign-in options)");
        }
        vaultText.textContent = lines.join(" • ");
        vaultText.style.color = v.passwordless_only ? "var(--warn)" : "var(--text)";
      }
    }

    el("startupSwitch").checked = !!data.windows_startup;
    if (!data.is_windows) {
      el("startupSwitch").disabled = true;
    }

    const overlay = el("windowLockOverlay");
    if (data.locked && data.shield_active) {
      const ls = data.lock_status || {};
      const c = ls.verified ? "var(--emerald)" : themeColor(ls.status_color, "var(--accent)");
      el("overlayTitle").textContent = ls.is_intruder ? "🚨 SNOOPER / INTRUDER DETECTED!" : "🛡️ FACEGUARD BIOMETRIC LOCK";
      el("overlayTitle").style.color = ls.is_intruder ? "var(--critical)" : "var(--text)";
      el("overlayStatus").textContent = ls.status_text || "LOOK AT CAMERA TO UNLOCK";
      el("overlayStatus").style.color = c;
      el("overlayRing").style.borderColor = c;
      el("overlaySweep").style.borderTopColor = c;
      overlay.classList.add("open");
    } else {
      overlay.classList.remove("open");
    }
  } catch (_) {
    disconnectStrikes += 1;
    el("statusText").textContent = "DISCONNECTED FROM BACKEND";
    el("statusText").style.color = "var(--critical)";
    if (disconnectStrikes >= 2) {
      closeOnBackendExit();
    }
  }
}

async function refreshCameras() {
  try {
    const data = await apiGet("/api/cameras");
    const sel = el("cameraSelect");
    const cur = sel.value;
    sel.innerHTML = "";
    (data.cameras || [0]).forEach((idx) => {
      const opt = document.createElement("option");
      opt.value = String(idx);
      opt.textContent = `Camera ${idx}`;
      sel.appendChild(opt);
    });
    if ([...sel.options].some((o) => o.value === cur)) {
      sel.value = cur;
    }
  } catch (_) {}
}

async function refreshEvents() {
  try {
    const data = await apiGet("/api/events");
    const list = el("eventsList");
    const items = data.events || [];
    if (items.length === 0) {
      list.innerHTML = "<li>No security events logged yet.</li>";
      return;
    }
    list.innerHTML = "";
    items.forEach((line) => {
      const li = document.createElement("li");
      li.textContent = line;
      list.appendChild(li);
    });
  } catch (_) {}
}

function wireControls() {
  document.querySelectorAll("#themeSeg button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const nextTheme = btn.dataset.theme === "dark" ? "dark" : "light";
      applyTheme(nextTheme);
      await savePartialConfig({ theme: nextTheme });
    });
  });

  document.querySelectorAll("#lockModeSeg button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll("#lockModeSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      await savePartialConfig({ lock_mode: btn.dataset.mode });
    });
  });

  el("cameraSelect").addEventListener("change", (e) => {
    savePartialConfig({ camera_index: Number(e.target.value) });
  });

  el("qualitySelect").addEventListener("change", (e) => {
    const [w, h] = e.target.value.split("x").map(Number);
    savePartialConfig({ capture_width: w, capture_height: h });
  });

  el("graceSlider").addEventListener("input", (e) => {
    el("graceVal").textContent = `${e.target.value}s`;
  });
  el("graceSlider").addEventListener("change", (e) => {
    savePartialConfig({ grace_period: Number(e.target.value) });
  });

  el("sensSlider").addEventListener("input", (e) => {
    el("sensVal").textContent = `${Math.round(Number(e.target.value) * 100)}%`;
  });
  el("sensSlider").addEventListener("change", (e) => {
    savePartialConfig({ sensitivity: Number(e.target.value) });
  });

  el("threshSlider").addEventListener("input", (e) => {
    el("threshVal").textContent = e.target.value;
  });
  el("threshSlider").addEventListener("change", (e) => {
    savePartialConfig({ match_threshold: Number(e.target.value) });
  });

  const switchBindings = [
    ["previewSwitch", "show_preview"],
    ["privacySwitch", "privacy_mode"],
    ["identitySwitch", "identity_only"],
    ["lowlightSwitch", "enhance_low_light"],
    ["livenessSwitch", "liveness_check"],
    ["eyeTrackingSwitch", "eye_tracking"],
    ["gazeLockSwitch", "gaze_lock"],
    ["logIntruderSwitch", "log_intruders"],
    ["faceUnlockOpenSwitch", "face_unlock_on_open"],
    ["autostartSwitch", "auto_start"],
  ];
  switchBindings.forEach(([id, key]) => {
    el(id).addEventListener("change", (e) => {
      savePartialConfig({ [key]: e.target.checked });
    });
  });

  el("startupSwitch").addEventListener("change", async (e) => {
    const res = await apiPost("/api/startup", { enabled: e.target.checked });
    if (!res.ok) {
      e.target.checked = !e.target.checked;
    }
  });

  el("startStopBtn").addEventListener("click", async () => {
    if (currentMonitoring) {
      await apiPost("/api/monitor/stop");
    } else {
      await apiPost("/api/monitor/start");
    }
    refreshStatus();
  });

  el("lockNowBtn").addEventListener("click", () => apiPost("/api/lock"));
  el("newProfileBtn").addEventListener("click", () => {
    openRegisterWizard({ profileId: null, defaultName: `User ${cachedProfiles.length + 1}`, append: false });
  });
  el("learnBtn").addEventListener("click", () => {
    const first = cachedProfiles[0];
    openRegisterWizard({
      profileId: first ? first.id : null,
      defaultName: first ? first.name : "Owner",
      append: false,
    });
  });
  el("angleBtn").addEventListener("click", () => {
    const first = cachedProfiles[0];
    openRegisterWizard({
      profileId: first ? first.id : null,
      defaultName: first ? first.name : "Owner",
      append: true,
    });
  });

  document.querySelectorAll("[data-add-angle]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const angle = btn.dataset.addAngle;
      const first = cachedProfiles[0];
      const res = await apiPost("/api/enroll", {
        name: first ? first.name : "Owner",
        profile_id: first ? first.id : null,
        append: !!first,
        stages: [angle],
      });
      if (res.ok) {
        el("registerWizardModal").classList.add("open");
        el("wizardSetupStep").style.display = "none";
        el("wizardCaptureStep").style.display = "flex";
        attachWizardStream(true);
        refreshStatus();
      }
    });
  });

  el("skipRegBtn").addEventListener("click", closeRegisterWizard);
  el("startRegBtn").addEventListener("click", async () => {
    el("regSetupErr").textContent = "";
    const angleSel = el("regAnglesSelect").value;
    const stages = angleSel === "all" ? null : [angleSel];
    const res = await apiPost("/api/enroll", {
      name: el("regNameInput").value,
      windows_account: el("regWinAccountInput") ? el("regWinAccountInput").value : "",
      pin: el("regPinInput").value,
      profile_id: wizardTargetProfileId,
      append: wizardAppendMode || (stages !== null && wizardTargetProfileId !== null),
      stages,
    });
    if (!res.ok) {
      el("regSetupErr").textContent = res.message || "Unable to start registration";
      return;
    }
    el("wizardSetupStep").style.display = "none";
    el("wizardCaptureStep").style.display = "flex";
    attachWizardStream(true);
    refreshStatus();
  });
  el("cancelRegBtn").addEventListener("click", async () => {
    await apiPost("/api/enroll/cancel");
    wasEnrolling = false;
    closeRegisterWizard();
    refreshStatus();
  });

  el("changePinBtn").addEventListener("click", () => {
    el("pinModalErr").textContent = "";
    el("newPinInput").value = "";
    el("pinModal").classList.add("open");
    el("newPinInput").focus();
  });
  el("cancelPinBtn").addEventListener("click", () => el("pinModal").classList.remove("open"));
  el("savePinBtn").addEventListener("click", async () => {
    const res = await apiPost("/api/pin", { pin: el("newPinInput").value });
    if (res.ok) {
      el("pinModal").classList.remove("open");
      refreshStatus();
    } else {
      el("pinModalErr").textContent = res.message || "Invalid PIN";
    }
  });
  el("newPinInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") el("savePinBtn").click();
    if (e.key === "Escape") el("cancelPinBtn").click();
  });

  const linkWinBtn = el("linkWinBtn");
  if (linkWinBtn) {
    linkWinBtn.addEventListener("click", async () => {
      const res = await apiPost("/api/link_windows");
      if (el("winVaultText") && res.message) {
        el("winVaultText").textContent = res.message;
      }
    });
  }

  el("overlayPinBtn").addEventListener("click", async () => {
    const res = await apiPost("/api/unlock_pin", { pin: el("overlayPinInput").value });
    if (res.ok) {
      el("overlayPinInput").value = "";
      el("overlayPinErr").textContent = "";
      refreshStatus();
    } else {
      el("overlayPinErr").textContent = res.message ? `❌ ${res.message}` : "❌ INCORRECT PIN — TRY AGAIN";
      el("overlayPinInput").value = "";
    }
  });
  el("overlayPinInput").addEventListener("input", () => (el("overlayPinErr").textContent = ""));
  el("overlayPinInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") el("overlayPinBtn").click();
  });
}

(async function init() {
  wireControls();
  const initial = await apiGet("/api/status");
  applyConfigToControls(initial.config);
  await refreshCameras();
  await refreshProfiles();
  await refreshStatus();
  await refreshEvents();
  if (initial.first_run) {
    openRegisterWizard({ profileId: null, defaultName: "Owner", append: false, isFirstRun: true });
  }
  setInterval(refreshStatus, 250);
  setInterval(refreshEvents, 3000);
})();
