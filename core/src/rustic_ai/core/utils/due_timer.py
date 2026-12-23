import threading
import time
from typing import Callable, Optional


class DueTimer:
    """One timer, due at the earliest time it was given.

    It calls ``on_due`` on its own thread, once. An agent only posts a message to its own inbox there, so that the work
    is done in its message handling, and gives the timer the next due time after that.
    """

    def __init__(self, on_due: Callable[[], None]):
        self._on_due = on_due
        self._timer: Optional[threading.Timer] = None
        self._due: Optional[float] = None
        self._lock = threading.Lock()
        self._stopped = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    def set(self, due: Optional[float]) -> None:
        """Be due at this time, in seconds since the epoch, or not at all. A timer that is due earlier is kept."""
        with self._lock:
            if self._stopped:
                return
            current = self._timer
            if due is None:
                self._timer = None
                self._due = None
                if current is not None:
                    current.cancel()
                return
            if current is not None and self._due is not None and self._due <= due:
                return

            def fire() -> None:
                with self._lock:
                    if self._stopped or self._timer is not timer:
                        return
                    self._timer = None
                    self._due = None
                self._on_due()

            wait = min(max(0.0, due - time.time()) + 0.01, threading.TIMEOUT_MAX)
            timer = threading.Timer(wait, fire)
            timer.daemon = True
            self._timer = timer
            self._due = due
        if current is not None:
            current.cancel()
        timer.start()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
