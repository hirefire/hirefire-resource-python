import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_lock = threading.RLock()
_installed = False


@contextmanager
def held() -> Iterator[None]:
    with _lock:
        yield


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
    _lock.acquire()


def _after_in_parent() -> None:
    _lock.release()


def _after_in_child() -> None:
    global _lock
    _lock = threading.RLock()
