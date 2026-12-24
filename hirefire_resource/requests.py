import asyncio
import threading
import time
import weakref
from collections.abc import Mapping
from typing import Any


def capacity(environ: Mapping[str, Any]) -> int | None:
    return 1 if environ.get("wsgi.multithread") is False else None


def _weak_handle(
    handle: asyncio.TimerHandle | None,
) -> weakref.ref[asyncio.TimerHandle] | None:
    if handle is None:
        return None
    try:
        return weakref.ref(handle)
    except TypeError:
        return None


class Requests:
    TICK = 1.0
    LATE = 0.1
    HOLD = 60
    _mutex: threading.Lock
    _running: int
    _most: int
    _capacity: int | None
    _open_second: int | None
    _loops: weakref.WeakKeyDictionary[
        asyncio.AbstractEventLoop, weakref.ref[asyncio.TimerHandle] | None
    ]
    _heard: int | None
    _asked: int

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

    def attend(self, loop: asyncio.AbstractEventLoop, measured: bool = True) -> None:
        stale: list[
            tuple[asyncio.AbstractEventLoop, weakref.ref[asyncio.TimerHandle] | None]
        ] = []
        with self._mutex:
            now = int(time.time())
            # A request without a start time, such as a health check, says nothing
            # about the requests that wait with it.
            if measured:
                self._heard = self._asked = now
            if loop in self._loops:
                return
            self._heard = now
            for seen in [seen for seen in list(self._loops) if not self._alive(seen)]:
                stale.append((seen, self._loops.pop(seen, None)))
            self._loops[loop] = None
        for seen, handle_ref in stale:
            self._cancel(seen, handle_ref)
        self._schedule(loop)

    def open_until(self) -> int | None:
        with self._mutex:
            if self._full():
                return self._open_second
            if any(self._alive(loop) for loop in list(self._loops)):
                return self._heard
            return None

    def close(self) -> None:
        with self._mutex:
            entries = list(self._loops.items())
            self._loops = weakref.WeakKeyDictionary()
            self._heard = None
        for loop, handle_ref in entries:
            self._cancel(loop, handle_ref)

    def reinit_after_fork(self) -> None:
        self._mutex = threading.Lock()
        self._running = 0
        self._most = 0
        self._capacity = None
        self._open_second = None
        self._loops = weakref.WeakKeyDictionary()
        self._heard = None
        self._asked = 0

    def _tick(
        self, loop_ref: weakref.ref[asyncio.AbstractEventLoop], due: float
    ) -> None:
        loop = loop_ref()
        if loop is None:
            return
        late = time.monotonic() - due > self.LATE
        with self._mutex:
            if loop not in self._loops:
                return
            now = int(time.time())
            # After a request blocked the loop, this runs before the requests that
            # waited are measured. So a late tick names no new second. The next
            # request, or the next tick on time, does.
            if not late or now - self._asked >= self.HOLD:
                self._heard = now
        self._schedule(loop)

    def _schedule(self, loop: asyncio.AbstractEventLoop) -> None:
        due = time.monotonic() + self.TICK
        try:
            handle = loop.call_later(self.TICK, self._tick, weakref.ref(loop), due)
        except RuntimeError:
            return
        handle_ref = _weak_handle(handle)
        with self._mutex:
            if loop in self._loops:
                self._loops[loop] = handle_ref
                return
        self._cancel(loop, handle_ref)

    @staticmethod
    def _alive(loop: asyncio.AbstractEventLoop) -> bool:
        return not loop.is_closed() and loop.is_running()

    @staticmethod
    def _cancel(
        loop: asyncio.AbstractEventLoop,
        handle_ref: weakref.ref[asyncio.TimerHandle] | None,
    ) -> None:
        handle = handle_ref() if handle_ref is not None else None
        if handle is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop or not Requests._alive(loop):
            handle.cancel()
            return
        try:
            loop.call_soon_threadsafe(handle.cancel)
        except (RuntimeError, AttributeError):
            handle.cancel()

    def _full(self) -> bool:
        return (
            self._capacity is not None
            and self._most <= self._capacity
            and self._running >= self._capacity
        )
