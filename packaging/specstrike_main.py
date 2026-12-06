"""SpecStrike.exe: the desktop app. A windowed app has no console, so output goes to a log file and a
startup failure is shown in a message box naming that file."""
from __future__ import annotations

import logging
import sys
import traceback
from datetime import datetime


def main() -> int:
    from atg.paths import app_home, default_projects, resource_root

    logs = app_home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_file = logs / "app.log"
    stream = open(log_file, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None or getattr(sys, "frozen", False):
        sys.stdout = sys.stderr = stream
    logging.basicConfig(stream=stream, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"--- SpecStrike started {datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
    try:
        from atg.server import app_window

        app_window(app_home(), default_projects(), resource_root() / "template")
        return 0
    except BaseException as error:  # noqa: BLE001 - the person must see why the window did not open
        traceback.print_exc()
        _message_box("SpecStrike could not start",
                     f"{type(error).__name__}: {error}\n\nDetails are in {log_file}")
        return 1


def _message_box(title: str, text: str) -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:  # noqa: BLE001 - not on Windows: the log has it
        pass


if __name__ == "__main__":
    sys.exit(main())
