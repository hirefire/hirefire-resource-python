from typing import Any

from hirefire_resource import HireFire
from hirefire_resource.middleware import process_request_queue_time
from hirefire_resource.middleware.wsgi import request_start_from_environ
from hirefire_resource.requests import capacity

__all__ = ["HireFireMiddleware"]


class HireFireMiddleware:
    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        requests = HireFire.configuration.requests
        requests.start(capacity(request.META))
        held = False
        try:
            process_request_queue_time(
                extract=lambda: request_start_from_environ(request.META)
            )
            response = self.get_response(request)
            if getattr(response, "streaming", False):
                response.close = _closing_then(response.close, requests.finish)
                held = True
            return response
        finally:
            if not held:
                requests.finish()


def _closing_then(close: Any, finish: Any) -> Any:
    closed = False

    def close_then_finish() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            close()
        finally:
            finish()

    return close_then_finish
