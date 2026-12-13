from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from hirefire_resource import HireFire, env
from hirefire_resource.middleware import _log_once, mark_measured
from hirefire_resource.requests import Requests, capacity


def request_start_from_environ(environ: Mapping[str, Any]) -> str | None:
    return env.clean(environ.get("HTTP_X_REQUEST_START")) or env.clean(
        environ.get("HTTP_X_QUEUE_START")
    )


def mark_request(mapping: object) -> bool:
    try:
        return mark_measured(mapping)
    except Exception as error:
        _log_once(error)
        return False


def start_request(environ: Mapping[str, Any]) -> Requests | None:
    try:
        configuration = HireFire.configuration
        if not configuration.samples_requests():
            return None
        requests = configuration.requests
        requests.start(capacity(environ))
        return requests
    except Exception as error:
        _log_once(error)
        return None


def finish_request(finish: Callable[[], None]) -> None:
    try:
        finish()
    except Exception as error:
        _log_once(error)


def hold_until_closed(
    result: Iterable[bytes], environ: Mapping[str, Any], finish: Callable[[], None]
) -> Iterable[bytes] | None:
    if isinstance(result, (list, tuple)):
        return None
    file_wrapper = environ.get("wsgi.file_wrapper")
    if isinstance(file_wrapper, type) and isinstance(result, file_wrapper):
        return None
    return _HeldUntilClosed(result, finish)


class _HeldUntilClosed:
    def __init__(self, result: Iterable[bytes], finish: Callable[[], None]) -> None:
        self._result = result
        self._finish = finish
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._result, "close", None)
            if callable(close):
                close()
        finally:
            finish_request(self._finish)
