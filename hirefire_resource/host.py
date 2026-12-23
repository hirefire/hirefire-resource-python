import importlib
import os
import sys
from typing import Any


def _has_worker_id(module: Any) -> bool:
    return module is not None and callable(getattr(module, "worker_id", None))


def _embedded(name: str) -> Any:
    if name in sys.modules:
        module = sys.modules[name]
    elif name in sys.builtin_module_names:
        try:
            module = importlib.import_module(name)
        except ImportError:
            return None
    else:
        return None
    return module if _has_worker_id(module) else None


uwsgi = _embedded("uwsgi")


def under_uwsgi() -> bool:
    return _has_worker_id(uwsgi)


def uwsgi_parent() -> bool:
    return _has_worker_id(uwsgi) and uwsgi.worker_id() == 0


def multiprocessing_parent() -> bool:
    # multiprocessing.active_children() would reap the children that have exited, and
    # the code that started them may wait for their exit itself. A forked process finds
    # the children of its parent in the list.
    module = sys.modules.get("multiprocessing.process")
    return any(
        child._parent_pid == os.getpid() and _runs(child)
        for child in list(getattr(module, "_children", ()))
    )


def _runs(child: Any) -> bool:
    from multiprocessing.connection import wait

    try:
        return not wait([child.sentinel], timeout=0)
    except (OSError, ValueError):
        return False
