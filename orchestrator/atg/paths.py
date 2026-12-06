"""Where things are, from a source checkout or from the packaged app (PyInstaller unpacks into `sys._MEIPASS`)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)


def resource_root() -> Path:
    """The folder that holds `agent/` and `template/`: the repository, or the app's bundle."""
    if FROZEN:
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


def app_home() -> Path:
    """Settings, the project list and logs."""
    return Path(os.environ.get("SPECSTRIKE_HOME") or Path.home() / ".specstrike")


def default_projects() -> Path:
    return Path.home() / "SpecStrike"


def tools_dir() -> Path:
    """Portable Java, Maven and Git the app downloads when the computer has none."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(os.environ.get("SPECSTRIKE_TOOLS") or Path(base) / "SpecStrike" / "tools")
