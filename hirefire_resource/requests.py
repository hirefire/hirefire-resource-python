import asyncio
import threading
import time
from collections.abc import Mapping
from typing import Any


def capacity(environ: Mapping[str, Any]) -> int | None:
    return 1 if environ.get("wsgi.multithread") is False else None


class Requests:
    TICK = 1.0
    _mutex: threading.Lock
    _running: int
    _most: int
    _capacity: int | None
    _open_second: int | None
    _loops: list[asyncio.AbstractEventLoop]
    _heard: int | None

    def __init__(self) -> None:
        self.reinit_after_fork()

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

    def attend(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._mutex:
            if any(seen is loop for seen in self._loops):
                return
            self._loops = [seen for seen in self._loops if not seen.is_closed()]
            self._loops.append(loop)
        self._tick(loop)

    def open_until(self) -> int | None:
        with self._mutex:
            if self._full():
                return self._open_second
            if any(not loop.is_closed() for loop in self._loops):
                return self._heard
            return None

    def close(self) -> None:
        with self._mutex:
            self._loops = []

    def reinit_after_fork(self) -> None:
        self._mutex = threading.Lock()
        self._running = 0
        self._most = 0
        self._capacity = None
        self._open_second = None
        self._loops = []
        self._heard = None

    def _tick(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._mutex:
            if not any(seen is loop for seen in self._loops):
                return
            self._heard = int(time.time())
        try:
            loop.call_later(self.TICK, self._tick, loop)
        except RuntimeError:
            pass

    def _full(self) -> bool:
        return (
            self._capacity is not None
            and self._most <= self._capacity
            and self._running >= self._capacity
        )
