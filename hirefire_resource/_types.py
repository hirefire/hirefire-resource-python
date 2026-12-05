from collections.abc import Callable, Coroutine
from typing import Any

Sampler = Callable[[], float | str | Coroutine[Any, Any, float | str]]
