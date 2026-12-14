from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any, TypeVar

from hirefire_resource.log import on_one_line, quote, safe_log

T = TypeVar("T")


class Probe:
    MAX_DEPTH = 16

    def __init__(self) -> None:
        self._start = time.monotonic()
        self._ops: list[dict[str, Any]] = []
        self._payload: dict[str, Any] | None = None

    @classmethod
    def start(cls) -> Probe:
        return cls()

    def measure(self, entry: Any, fn: Callable[[], T]) -> T:
        op_start = time.monotonic()
        result = fn()
        self.record(entry, self._elapsed_ms(op_start))
        return result

    def record(self, entry: Any, ms: float) -> Probe:
        self._payload = None
        if not isinstance(entry, dict):
            entry = {}
        queues = entry.get("queues")
        options = entry.get("options")
        strategy = entry.get("strategy")
        adapter = entry.get("adapter")
        self._ops.append(
            {
                "adapter": None if adapter == "" else _json_safe(adapter),
                "strategy": "" if strategy is None else str(strategy),
                "queues": _json_safe(queues) if isinstance(queues, list) else [],
                "options": _json_safe(options) if isinstance(options, dict) else {},
                "ms": _json_safe(round(float(ms), 3)),
            }
        )
        return self

    def finish(self) -> dict[str, Any]:
        if self._payload is None:
            self._payload = {
                "wave_ms": self._elapsed_ms(self._start),
                "ops": [dict(op) for op in self._ops],
            }
        return self._payload

    def log_to(self, logger: Any) -> None:
        payload = self.finish()
        safe_log(
            logger,
            "info",
            f"[HireFire] sample_job_queues wave_ms={payload['wave_ms']} "
            f"ops={len(payload['ops'])}",
        )
        for op in payload["ops"]:
            queues = on_one_line(",".join(str(q) for q in op.get("queues") or []))
            strategy = on_one_line(str(op.get("strategy") or ""))
            safe_log(
                logger,
                "info",
                f"[HireFire] sample adapter={quote(op.get('adapter'))} "
                f"strategy={strategy} queues={queues} ms={op.get('ms')}",
            )

    def _elapsed_ms(self, from_time: float) -> float:
        return round((time.monotonic() - from_time) * 1000.0, 3)


def _json_safe(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth >= Probe.MAX_DEPTH:
        return None
    if isinstance(value, list):
        return [_json_safe(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item, depth + 1) for key, item in value.items()}
    return None
