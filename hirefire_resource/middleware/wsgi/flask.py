from collections.abc import Iterable, Mapping
from typing import Any

from hirefire_resource.middleware import (
    _log_once,
    inner_app,
    process_request_queue_time,
)
from hirefire_resource.middleware.wsgi import (
    finish_request,
    hold_until_closed,
    mark_request,
    request_start_from_environ,
    start_request,
)

__all__ = ["HireFireMiddleware"]


class HireFireMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = inner_app(app, "wsgi_app")

    def __call__(
        self, environ: Mapping[str, Any], start_response: Any
    ) -> Iterable[bytes]:
        if not mark_request(environ):
            return self.app(environ, start_response)
        requests = start_request(environ)
        held = None
        try:
            process_request_queue_time(
                extract=request_start_from_environ, source=environ
            )
            result = self.app(environ, start_response)
            if requests is not None:
                try:
                    held = hold_until_closed(result, environ, requests.finish)
                except Exception as error:
                    _log_once(error)
            return result if held is None else held
        finally:
            if requests is not None and held is None:
                finish_request(requests.finish)
