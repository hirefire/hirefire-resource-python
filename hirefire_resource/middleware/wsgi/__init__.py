from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from hirefire_resource.identity import presence


def request_start_from_environ(environ: Mapping[str, Any]) -> str | None:
    return presence(environ.get("HTTP_X_REQUEST_START")) or presence(
        environ.get("HTTP_X_QUEUE_START")
    )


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
            if close is not None:
                close()
        finally:
            self._finish()
