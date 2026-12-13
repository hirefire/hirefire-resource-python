import importlib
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
