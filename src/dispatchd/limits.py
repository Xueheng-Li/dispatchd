"""Core numeric bounds and neutral XDG directory helpers for dispatchd."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import _platform

MAX_ACTIVE_RANGE = (1, 10)
MAX_SCHEDULED_RANGE = (1, 5)
MAX_SCHEDULED_DEFAULT = 2
QUESTION_TIMEOUT_RANGE = (2, 30)
QUESTION_TIMEOUT_DEFAULT = 5
RETRACT_WINDOW_RANGE = (1, 15)
RETRACT_WINDOW_DEFAULT = 15

REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)


def sanitize_reasoning_effort(value: Any) -> str | None:
    """Return *value* if it is a recognized reasoning effort level, else None."""
    return value if isinstance(value, str) and value in REASONING_EFFORTS else None


def valid_max_active(v: Any) -> int | None:
    """Return integer within MAX_ACTIVE_RANGE (rejecting bool), else None."""
    lo, hi = MAX_ACTIVE_RANGE
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def valid_max_scheduled(v: Any) -> int | None:
    """Return integer within MAX_SCHEDULED_RANGE (rejecting bool), else None."""
    lo, hi = MAX_SCHEDULED_RANGE
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def valid_question_timeout(v: Any) -> int | None:
    """Return integer within QUESTION_TIMEOUT_RANGE (rejecting bool), else None."""
    lo, hi = QUESTION_TIMEOUT_RANGE
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def valid_retract_window(v: Any) -> int | None:
    """Return integer within RETRACT_WINDOW_RANGE (rejecting bool), else None."""
    lo, hi = RETRACT_WINDOW_RANGE
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def default_core_data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve neutral data directory via DISPATCHD_DATA_DIR, XDG_DATA_HOME, or OS local app dir."""
    env = os.environ if environ is None else environ
    raw = str(env.get("DISPATCHD_DATA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    xdg = str(env.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "dispatchd" / "tasks"
    if _platform.is_windows():
        local_app = str(env.get("LOCALAPPDATA") or "").strip()
        base = Path(local_app).expanduser() if local_app else (Path.home() / "AppData" / "Local")
        return base / "dispatchd" / "tasks"
    return Path.home() / ".local" / "share" / "dispatchd" / "tasks"
