import json
import logging
import re

from hirefire_resource import fork_guard
from hirefire_resource.identity import env

fork_guard.install()

_RUN = re.compile(r"[^ \t\n\v\f\r]+")
_QUERY = re.compile(r"[?#].*", re.S)


def redact(text: str) -> str:
    return _RUN.sub(_hide_credentials, text)


def address(url: str) -> str:
    return _QUERY.sub("", _on_one_line(redact(url)))


def _hide_credentials(run: re.Match[str]) -> str:
    text = run.group()
    start = text.find("://")
    stop = text.rfind("@")
    if start >= 0 and stop >= start + 3:
        return f"{text[: start + 3]}***{text[stop:]}"
    return text


def quote(value: object) -> str:
    if isinstance(value, str):
        return _on_one_line(json.dumps(value, ensure_ascii=False))
    return repr(value)


def format_error(error: BaseException) -> str:
    try:
        return _on_one_line(redact(f"{type(error).__name__}: {error}"))
    except Exception:
        return f"an error that cannot be shown ({type(error).__name__})"


def _on_one_line(text: str) -> str:
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in text
    )


def verbose() -> bool:
    value = env("HIREFIRE_VERBOSE")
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
