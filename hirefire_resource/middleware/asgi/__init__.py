import asyncio
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from typing import Any

from hirefire_resource import HireFire
from hirefire_resource.identity import presence
from hirefire_resource.middleware import mark_measured, process_request_queue_time

__all__ = [
    "HireFireMiddleware",
    "Receive",
    "Scope",
    "Send",
    "request_start_from_scope",
]

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


def _decode_header_value(header_value: object) -> str:
    if isinstance(header_value, (bytes, bytearray)):
        return header_value.decode("utf-8", "replace")
    return str(header_value)


def request_start_from_scope(scope: Mapping[str, Any]) -> str | None:
    queue_start: str | None = None
    for header_name, header_value in scope.get("headers", []):
        if isinstance(header_name, (bytes, bytearray)):
            name = header_name.lower()
        else:
            name = str(header_name).lower().encode("utf-8")
        if name == b"x-request-start":
            value = presence(_decode_header_value(header_value))
            if value is not None:
                return value
        elif name == b"x-queue-start" and queue_start is None:
            queue_start = presence(_decode_header_value(header_value))
    return queue_start


class HireFireMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and mark_measured(scope):
            _attend()
            process_request_queue_time(extract=request_start_from_scope, source=scope)
        await self.app(scope, receive, send)


def _attend() -> None:
    try:
        configuration = HireFire.configuration
        if configuration.samples_requests():
            configuration.requests.attend(asyncio.get_running_loop())
    except Exception:
        pass
