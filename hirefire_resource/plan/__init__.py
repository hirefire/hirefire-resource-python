import importlib
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from hirefire_resource import fork_guard
from hirefire_resource.log import format_error, quote, safe_log

ADAPTERS = {
    "celery": "hirefire_resource.macro.celery",
    "rq": "hirefire_resource.macro.rq",
    "dramatiq": "hirefire_resource.macro.dramatiq",
}

MAX_QUEUES = 64
MAX_QUEUE_NAME_BYTES = 128

_import_errors: dict[str, Exception] = {}


def _ready(module: object) -> bool:
    return module is not None and not getattr(
        getattr(module, "__spec__", None), "_initializing", False
    )


def any_library_loaded() -> bool:
    return any(_ready(sys.modules.get(adapter)) for adapter in ADAPTERS)


def load_macro(adapter: str) -> Any:
    if not _ready(sys.modules.get(adapter)):
        return None
    loaded = sys.modules.get(ADAPTERS[adapter])
    if _ready(loaded):
        return loaded
    if adapter not in _import_errors:
        try:
            with fork_guard.held():
                return importlib.import_module(ADAPTERS[adapter])
        except Exception as error:
            _import_errors[adapter] = error
    return _import_errors[adapter]


def attach_macros(logger: object) -> None:
    _each_macro(logger, "attach", lambda _name, macro: macro.attach())


@contextmanager
def around_job_queue_sample(logger: object) -> Iterator[None]:
    tokens: dict[str, object] = {}

    def before(name: str, macro: Any) -> None:
        tokens[name] = macro.before_sample_job_queues()

    def after(name: str, macro: Any) -> None:
        if name in tokens:
            macro.after_sample_job_queues(tokens[name])

    _each_macro(logger, "before_sample_job_queues", before)
    try:
        yield
    finally:
        _each_macro(logger, "after_sample_job_queues", after)


def reinit_macros_after_fork(logger: object) -> None:
    _each_macro(
        logger,
        "reinit_after_fork",
        lambda _name, macro: macro.reinit_after_fork(),
        imported_only=True,
    )


def release_macros(logger: object) -> None:
    _each_macro(
        logger, "release", lambda _name, macro: macro.release(), imported_only=True
    )


def _each_macro(
    logger: object,
    hook: str,
    call: Callable[[str, Any], None],
    imported_only: bool = False,
) -> None:
    for name in ADAPTERS:
        try:
            if imported_only and ADAPTERS[name] not in sys.modules:
                continue
            macro = load_macro(name)
            if macro is not None and not isinstance(macro, Exception):
                call(name, macro)
        except Exception as error:
            resolved_logger = (
                logger()
                if callable(logger) and not hasattr(logger, "error")
                else logger
            )
            safe_log(
                resolved_logger,
                "error",
                f"[HireFire] {hook} for {quote(name)} raised {format_error(error)}",
            )
