from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


def _ensure_project_venv() -> None:
    if os.environ.get("_FACEGUARD_VENV_BOOTSTRAPPED") == "1":
        return
    project_root = Path(__file__).resolve().parent
    venv_dir = project_root / ".venv"
    if Path(sys.prefix).resolve() == venv_dir.resolve():
        return
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_python.exists():
        env = dict(os.environ, _FACEGUARD_VENV_BOOTSTRAPPED="1")
        result = subprocess.run([str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]], env=env)
        sys.exit(result.returncode)


if __name__ == "__main__":
    _ensure_project_venv()

from faceguard.app import FaceGuardApp, main
from faceguard.engine import FaceEngine
from faceguard.shield import BiometricLockShield

__all__ = ["FaceGuardApp", "FaceEngine", "BiometricLockShield", "main"]

if __name__ == "__main__":
    main()

