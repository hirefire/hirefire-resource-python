from collections.abc import Callable, Coroutine
from typing import Any, TypeAlias

QueueName: TypeAlias = str | list[str] | tuple[str, ...]
Sampler: TypeAlias = Callable[[], float | str | Coroutine[Any, Any, float | str]]
