import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager


class _Gate:
    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writers_waiting = 0
        self._writer_active = False
        self._local = threading.local()

    def acquire_read(self) -> bool:
        depth = getattr(self._local, "depth", 0)
        if depth > 0:
            self._local.depth = depth + 1
            return False
        with self._cond:
            while self._writer_active or self._writers_waiting > 0:
                self._cond.wait()
            self._readers += 1
        self._local.depth = 1
        return True

    def release_read(self, outermost: bool) -> None:
        if not outermost:
            self._local.depth -= 1
            return
        self._local.depth = 0
        with self._cond:
            self._readers -= 1
            if self._writers_waiting > 0:
                self._cond.notify_all()

    def acquire_write(self) -> None:
        own = 1 if getattr(self._local, "depth", 0) > 0 else 0
        with self._cond:
            self._writers_waiting += 1
            try:
                while self._writer_active or self._readers > own:
                    self._cond.wait()
                self._writer_active = True
            finally:
                self._writers_waiting -= 1

    def release_write(self) -> None:
        with self._cond:
            self._writer_active = False
            self._cond.notify_all()


_gate = _Gate()
_installed = False


@contextmanager
def held() -> Iterator[None]:
    gate = _gate
    outermost = gate.acquire_read()
    try:
        yield
    finally:
        if gate is _gate:
            gate.release_read(outermost)


def install() -> None:
    global _installed
    if _installed or not hasattr(os, "register_at_fork"):
        return
    _installed = True
    os.register_at_fork(
        before=_before,
        after_in_parent=_after_in_parent,
        after_in_child=_after_in_child,
    )


def _before() -> None:
    _gate.acquire_write()


def _after_in_parent() -> None:
    _gate.release_write()


def _after_in_child() -> None:
    global _gate
    _gate = _Gate()
