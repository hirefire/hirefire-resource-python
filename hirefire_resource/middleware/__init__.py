import math
import re
import time
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

from hirefire_resource import HireFire, env
from hirefire_resource.log import format_error
from hirefire_resource.utility import round_half_up

MEASURED = "hirefire.measured"
REQUEST_QUEUE_TIME_LIMIT = 60_000

_LEADING_NUMBER = re.compile(
    r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)", re.ASCII
)


def inner_app(app: Any, name: str) -> Any:
    return getattr(app, name) if hasattr(type(app), name) else app


def mark_measured(mapping: object) -> bool:
    if isinstance(mapping, Mapping) and mapping.get(MEASURED):
        return False
    if isinstance(mapping, MutableMapping):
        mapping[MEASURED] = True
    return True


def process_request_queue_time(
    request_start: str | None = None,
    *,
    extract: Callable[..., object | None] | None = None,
    source: Any = None,
) -> bool:
    try:
        configuration = HireFire.configuration
        if not configuration.samples_requests():
            return False

        raw: object | None = request_start
        if extract is not None:
            raw = extract(source) if source is not None else extract()
        request_start = env.clean(raw)
        if not request_start:
            return False

        request_queue_time = calculate_request_queue_time(request_start)
        if request_queue_time is None:
            return False

        configuration.sample_request_queue_time(request_queue_time)
        return True
    except Exception as error:
        _log_once(error)
        return False


def _log_once(error: Exception) -> None:
    HireFire.configuration.once.log(
        "error",
        "middleware_error",
        lambda: f"[HireFire] Middleware error: {format_error(error)}",
        key=type(error).__name__,
    )


def calculate_request_queue_time(request_start: str) -> int | None:
    value = _parse_timestamp(request_start)
    if value is None or not math.isfinite(value) or value < 1e9:
        return None

    if value < 1e11:
        milliseconds = value * 1000
    elif value < 1e14:
        milliseconds = value
    elif value < 1e17:
        milliseconds = value / 1000
    else:
        milliseconds = value / 1_000_000

    request_queue_time = int(time.time() * 1000) - int(round_half_up(milliseconds))
    return min(max(request_queue_time, 0), REQUEST_QUEUE_TIME_LIMIT)


def _parse_timestamp(request_start: str) -> float | None:
    text = str(request_start)
    if text.startswith("t="):
        text = text[2:]

    match = _LEADING_NUMBER.match(text)
    return float(match.group(1)) if match else None
