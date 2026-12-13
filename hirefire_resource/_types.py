from collections.abc import Callable, Coroutine
from decimal import Decimal
from fractions import Fraction
from typing import Any, TypeAlias

QueueName: TypeAlias = str | list[str] | tuple[str, ...]
SampleValue: TypeAlias = float | Decimal | Fraction | str
Sampler: TypeAlias = Callable[[], SampleValue | Coroutine[Any, Any, SampleValue]]
