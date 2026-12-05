import threading
import time
from collections.abc import Mapping
from typing import Any


def capacity(environ: Mapping[str, Any]) -> int | None:
    return 1 if environ.get("wsgi.multithread") is False else None


class Requests:
    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._running = 0
        self._most = 0
        self._capacity: int | None = None
        self._open_second: int | None = None

    def start(self, capacity: int | None) -> None:
        with self._mutex:
            self._capacity = capacity
            self._running += 1
            self._most = max(self._most, self._running)
            self._open_second = int(time.time())

    def finish(self) -> None:
        with self._mutex:
            if self._running > 0:
                self._running -= 1
            self._open_second = int(time.time())

    def open_until(self) -> int | None:
        with self._mutex:
            return self._open_second if self._full() else None

    def reinit_after_fork(self) -> None:
        self._mutex = threading.Lock()
        self._running = 0
        self._most = 0
        self._capacity = None
        self._open_second = None

    def _full(self) -> bool:
        return (
            self._capacity is not None
            and self._most <= self._capacity
            and self._running >= self._capacity
        )
