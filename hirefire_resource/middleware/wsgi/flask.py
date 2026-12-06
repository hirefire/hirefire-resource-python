from collections.abc import Iterable, Mapping
from typing import Any

from hirefire_resource import HireFire
from hirefire_resource.middleware import process_request_queue_time
from hirefire_resource.middleware.wsgi import (
    hold_until_closed,
    request_start_from_environ,
)
from hirefire_resource.requests import capacity

__all__ = ["HireFireMiddleware"]


class HireFireMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    def __call__(
        self, environ: Mapping[str, Any], start_response: Any
    ) -> Iterable[bytes]:
        requests = HireFire.configuration.requests
        requests.start(capacity(environ))
        held = None
        try:
            process_request_queue_time(
                extract=lambda: request_start_from_environ(environ)
            )
            result = self.app(environ, start_response)
            held = hold_until_closed(result, environ, requests.finish)
            return result if held is None else held
        finally:
            if held is None:
                requests.finish()
