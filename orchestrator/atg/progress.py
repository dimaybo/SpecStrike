"""Progress events and cooperative cancellation for the long steps (plan, generate, run).

A step reports what it starts and finishes through `Progress.event`, and calls `Progress.check` where it
can stop cleanly: between tags, and between turns of an agent session. A cancelled step keeps what it
finished (committed tags stay) and drops the unfinished part. The CLI passes nothing and gets `NO_PROGRESS`.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


class Cancelled(Exception):
    """The person asked the operation to stop."""


@dataclass(frozen=True)
class Event:
    seq: int
    at: float
    kind: str
    """e.g. `tag_started`, `tag_finished`, `tests_finished`, `cost`, `message`."""
    data: dict = field(default_factory=dict)


class Progress:
    """Thread-safe: the operation's thread emits and checks, the server reads and cancels."""

    def __init__(self) -> None:
        self._events: list[Event] = []
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._cancel = threading.Event()

    def event(self, kind: str, **data) -> None:
        with self._changed:
            self._events.append(Event(len(self._events), time.time(), kind, data))
            self._changed.notify_all()

    def events(self, since: int = 0) -> list[Event]:
        with self._lock:
            return self._events[since:]

    def wait(self, since: int, timeout: float) -> list[Event]:
        """Events after `since`, waiting up to `timeout` seconds for one to arrive."""
        with self._changed:
            if len(self._events) <= since:
                self._changed.wait(timeout)
            return self._events[since:]

    def cancel(self) -> None:
        self._cancel.set()
        self.event("cancel_requested")

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()


class _NoProgress(Progress):
    def event(self, kind: str, **data) -> None:
        pass


NO_PROGRESS = _NoProgress()
