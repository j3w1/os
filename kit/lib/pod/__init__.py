"""Pod: bounded local policy helpers for an in-session Orca coordinator."""

import importlib.util
import os
from pathlib import Path
import re


def _acquire_runtime_lock() -> None:
    if os.geteuid() == 0 or os.environ.get("POD_RUNTIME_LOCK_HELD") == str(os.getpid()):
        return
    script = Path(__file__).with_name("scripts") / "pod.py"
    spec = importlib.util.spec_from_file_location("_pod_runtime_lock", script) if script.is_file() else None
    if spec is not None and spec.loader is not None:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._acquire_runtime_lock()


_acquire_runtime_lock()


def _version() -> str:
    """The repository VERSION, which every installed copy carries beside this file."""
    try:
        text = Path(__file__).with_name("VERSION").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "unknown"
    return text if re.fullmatch(r"\d+\.\d+\.\d+", text) else "unknown"


__version__ = _version()
