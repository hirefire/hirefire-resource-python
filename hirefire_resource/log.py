import json
import logging
import re
import threading
from collections.abc import Callable, Hashable
from typing import TYPE_CHECKING

from hirefire_resource import env, fork_guard

if TYPE_CHECKING:
    from hirefire_resource.configuration import Configuration

fork_guard.install()

_RUN = re.compile(r"[^ \t\n\v\f\r]+")
_QUERY = re.compile(r"[?#].*", re.S)
_QUERY_START = re.compile(r"[?#]")


def redact(text: str) -> str:
    return _RUN.sub(_hide_credentials, text)


def address(url: str) -> str:
    return _QUERY.sub("", on_one_line(_hide_url_credentials(url)))


def _hide_credentials(run: re.Match[str]) -> str:
    return _hide_url_credentials(run.group())


def _hide_url_credentials(text: str) -> str:
    start = text.find("://")
    if start < 0:
        return text
    rest = start + 3
    query = _QUERY_START.search(text, rest)
    end = query.start() if query else len(text)
    if "@" in text[end:]:
        return f"{text[:rest]}***"
    stop = text.rfind("@", rest)
    head = text[:end] if stop < 0 else f"{text[:rest]}***{text[stop:end]}"
    return f"{head}{text[end]}***" if query else head


def quote(value: object) -> str:
    if isinstance(value, str):
        return on_one_line(json.dumps(value, ensure_ascii=False))
    return on_one_line(repr(value))


def format_error(error: BaseException) -> str:
    try:
        return on_one_line(redact(f"{type(error).__name__}: {error}"))
    except Exception:
        return f"an error that cannot be shown ({type(error).__name__})"


def on_one_line(text: str) -> str:
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in text
    )


def verbose() -> bool:
    value = env.get("HIREFIRE_VERBOSE")
    return value is not None and value.lower() not in ("0", "false", "no")


def safe_log(logger: object, level: str, message: str) -> None:
    try:
        with fork_guard.held():
            if isinstance(logger, logging.Logger) and not logger.hasHandlers():
                _print(logger, level, message)
                return
            method = getattr(logger, level, None)
            if callable(method):
                method(message)
    except Exception:
        pass


def _print(logger: logging.Logger, level: str, message: str) -> None:
    threshold = logger.level or logging.INFO
    if not logger.disabled and getattr(logging, level.upper()) >= threshold:
        print(message, flush=True)


class Once:
    LIMIT = 256

    def __init__(self, configuration: "Configuration") -> None:
        self._configuration = configuration
        self._mutex = threading.Lock()
        self._seen: dict[str, dict[Hashable, bool]] = {}

    def log(
        self, level: str, kind: str, message: Callable[[], str], key: Hashable = None
    ) -> None:
        with self._mutex:
            seen = self._seen.setdefault(kind, {})
            if key in seen:
                return
            while len(seen) >= self.LIMIT:
                del seen[next(iter(seen))]
            seen[key] = True
        safe_log(self._configuration.logger, level, message())

    def unlock_after_fork(self) -> None:
        self._mutex = threading.Lock()
