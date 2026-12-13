import asyncio
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

from hirefire_resource._types import Sampler, SampleValue

_T = TypeVar("_T")


class JobQueue:
    def __init__(self, name: str, sampler: Sampler) -> None:
        self.name = str(name)
        self._sampler = sampler

    def sample(self) -> SampleValue:
        value = self._sampler()
        if isinstance(value, Coroutine):
            with asyncio.Runner() as runner:
                runner.get_loop().set_default_executor(_DaemonThreads())
                return runner.run(value)
        return value


class _DaemonThreads(ThreadPoolExecutor):
    def submit(
        self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any
    ) -> "Future[_T]":
        future: Future[_T] = Future()

        def run() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as error:
                future.set_exception(error)

        threading.Thread(target=run, name="hirefire-sample-call", daemon=True).start()
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        pass
