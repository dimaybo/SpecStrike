"""No console windows for child processes of the desktop app.

The app has no console, so Windows gives every console program it starts (git, Maven, the agent's shell
commands, the Claude Code CLI the Agent SDK launches, and their children) a new visible window. Started with
CREATE_NO_WINDOW they get a hidden console instead, which their own children inherit. Patching `Popen` covers
processes started by libraries too: asyncio's Windows subprocesses are `subprocess.Popen` underneath.
"""
from __future__ import annotations

import subprocess
import sys

_patched = False


def hide_child_consoles() -> None:
    global _patched
    if sys.platform != "win32" or _patched:
        return
    original = subprocess.Popen.__init__
    own_console = subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS

    def __init__(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0) or 0
        if len(args) < 14 and not flags & own_console:  # creationflags is Popen's 14th parameter
            kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = __init__
    _patched = True
