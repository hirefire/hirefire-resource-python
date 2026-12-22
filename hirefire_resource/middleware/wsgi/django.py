from typing import Any

from hirefire_resource.middleware import (
    _log_once,
    mark_measured,
    process_request_queue_time,
)
from hirefire_resource.middleware.wsgi import (
    finish_request,
    request_start_from_environ,
    start_request,
)

__all__ = ["HireFireMiddleware"]


class HireFireMiddleware:
    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        meta = _measure_meta(request)
        if meta is None:
            return self.get_response(request)
        requests = start_request(meta)
        held = False
        try:
            process_request_queue_time(extract=request_start_from_environ, source=meta)
            response = self.get_response(request)
            if requests is not None:
                held = _hold_streaming_response(response, requests.finish)
            return response
        finally:
            if requests is not None and not held:
                finish_request(requests.finish)


def _measure_meta(request: Any) -> Any:
    try:
        scope = getattr(request, "scope", None)
        if scope is not None and not mark_measured(scope):
            return None
        meta = request.META
        return meta if mark_measured(meta) else None
    except Exception as error:
        _log_once(error)
        return None


def _hold_streaming_response(response: Any, finish: Any) -> bool:
    try:
        if not getattr(response, "streaming", False):
            return False
        response.close = _closing_then(getattr(response, "close", None), finish)
        return True
    except Exception as error:
        _log_once(error)
        return False


def _closing_then(close: Any, finish: Any) -> Any:
    closed = False

    def close_then_finish() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            if callable(close):
                close()
        finally:
            finish_request(finish)

    return close_then_finish
