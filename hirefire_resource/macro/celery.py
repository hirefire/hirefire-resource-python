import asyncio
import functools
import json
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TypeVar, cast

from amqp import spec as amqp_spec
from amqp.exceptions import ChannelError
from celery import Celery
from celery.signals import before_task_publish
from dateutil.parser import parse

from hirefire_resource import env
from hirefire_resource._types import QueueName
from hirefire_resource.errors import SampleIncompleteError, SampleNotReadyError
from hirefire_resource.log import address, format_error, quote, safe_log
from hirefire_resource.macro.helpers.rabbitmq import rabbitmq_queue_missing
from hirefire_resource.plan import hooks as _plan_hooks
from hirefire_resource.strategy import JQS
from hirefire_resource.utility import normalize_queues

__all__ = [
    "async_job_queue_latency",
    "async_job_queue_size",
    "async_job_queue_working",
    "job_queue_latency",
    "job_queue_size",
    "job_queue_working",
]

before_sample_job_queues = _plan_hooks.before_sample_job_queues
after_sample_job_queues = _plan_hooks.after_sample_job_queues
supports_plan_strategy = _plan_hooks.supports_plan_strategy
attach = _plan_hooks.attach
release = _plan_hooks.release

AMQP_AVAILABLE = True
_PLAN_OPTION_SCHEMA = {JQS: {"skip_working": "boolean"}}
_HELD_TASKS_INSPECT_TIMEOUT = 1.0
_HELD_TASKS_INSPECT_BUDGET = 2.0
_HELD_TASKS_REFRESH_INTERVAL = 5.0
_HELD_TASKS_MAX_AGE = 30.0
_HELD_TASKS_IDLE_TIMEOUT = 60.0
_HELD_TASKS_NOT_READY = "Celery has not counted the tasks its workers hold yet."
_DELAYED_DELIVERY_PREFIX = re.compile(r"\A(?:[01]\.){28}")

_held_tasks_lock = threading.Lock()
_held_tasks: dict[object, "_HeldTasks"] = {}
_owned_apps: "weakref.WeakSet[Celery]" = weakref.WeakSet()
_owned_lock = threading.Lock()
_owned_by_url: "dict[str, Celery]" = {}
_DUE_SCAN_LIMIT = 1000
_DUE_SCAN_CHUNK = 100
_DUE_PEEK_LIMIT = 10


def plan_options(strategy: object, options: object) -> dict[str, Any]:
    return _plan_hooks.extract_plan_options(strategy, options, _PLAN_OPTION_SCHEMA)


def reinit_after_fork() -> None:
    global _held_tasks_lock, _held_tasks, _owned_lock, _owned_by_url
    _held_tasks_lock = threading.Lock()
    _held_tasks = {}
    _owned_lock = threading.Lock()
    _owned_by_url = {}


def queues_required() -> bool:
    return True


def _get_queue_arguments_from_app(
    app: Any, queues: set[str] | tuple[str, ...]
) -> dict[str, Any]:
    queue_args = {}
    task_queues = getattr(app.conf, "task_queues", None) or []
    for q in task_queues:
        queue_name = getattr(q, "name", None)
        if queue_name and queue_name in queues:
            queue_args[queue_name] = getattr(q, "queue_arguments", None)
    return queue_args


_F = TypeVar("_F", bound=Callable[..., Any])


def mitigate_connection_reset_error(
    retries: int = 2, delay: float = 0
) -> Callable[[_F], _F]:
    def decorator(func: _F) -> _F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            for _ in range(retries - 1):
                try:
                    return func(*args, **kwargs)
                except ConnectionResetError:
                    if delay:
                        time.sleep(delay)
            return func(*args, **kwargs)

        return cast(_F, wrapper)

    return decorator


_SAMPLE_BROKER_TIMEOUT = 5.0


def _sample_transport_options(url: str) -> dict[str, float]:
    scheme = url.partition(":")[0].lower()
    if scheme in ("redis", "rediss"):
        return {
            "socket_timeout": _SAMPLE_BROKER_TIMEOUT,
            "socket_connect_timeout": _SAMPLE_BROKER_TIMEOUT,
        }
    if scheme in ("amqp", "amqps", "pyamqp"):
        return {
            "read_timeout": _SAMPLE_BROKER_TIMEOUT,
            "write_timeout": _SAMPLE_BROKER_TIMEOUT,
        }
    return _any_transport_timeouts()


def _any_transport_timeouts() -> dict[str, float]:
    return {
        "socket_timeout": _SAMPLE_BROKER_TIMEOUT,
        "socket_connect_timeout": _SAMPLE_BROKER_TIMEOUT,
        "read_timeout": _SAMPLE_BROKER_TIMEOUT,
        "write_timeout": _SAMPLE_BROKER_TIMEOUT,
    }


def _owned_celery_app(url: str) -> Celery:
    with _owned_lock:
        app = _owned_by_url.get(url)
        if app is None:
            app = _owned_by_url[url] = _new_owned_celery_app(url)
        return app


def _new_owned_celery_app(url: str) -> Celery:
    app = Celery(broker=url, set_as_current=False)
    _owned_apps.add(app)
    app.conf.broker_pool_limit = None
    app.conf.broker_transport_options = _sample_transport_options(url)
    app.conf.broker_connection_timeout = _SAMPLE_BROKER_TIMEOUT
    app.conf.broker_connection_retry = False
    app.conf.broker_connection_retry_on_startup = False
    app.conf.broker_connection_max_retries = 0
    return app


@contextmanager
def _opened(connection: Any) -> Iterator[Any]:
    try:
        connection._ensure_connection(
            max_retries=0,
            interval_start=0,
            reraise_as_library_errors=True,
        )
        yield connection
    finally:
        connection.release()


def _sample_connection(app: Celery, url: str) -> Any:
    try:
        connection = app.connection(url)
    except ValueError:
        raise ValueError(f"Invalid broker URL: {address(url)}") from None
    return _opened(connection)


def _followed_connection(app: Any) -> Any:
    return _opened(
        app.connection_for_read(
            transport_options=_any_transport_timeouts(),
            connect_timeout=_SAMPLE_BROKER_TIMEOUT,
        )
    )


@contextmanager
def _caller_connection(app: Any) -> Iterator[Any]:
    with app.connection_or_acquire() as connection:
        connection.connect()
        yield connection


class _FollowedApp:
    __slots__ = ("app",)

    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def main(self) -> Any:
        return self.app.main

    def __eq__(self, other: object) -> bool:
        target = other.app if isinstance(other, _FollowedApp) else other
        return bool(self.app == target)


def _connection(app: Any, url: str | None, *, followed: bool = False) -> Any:
    if url is not None:
        return _sample_connection(app, url)
    if followed:
        return _followed_connection(app)
    return _caller_connection(app)


@contextmanager
def _channels(connection: Any) -> Iterator[Callable[[], Any]]:
    channel = connection.channel()

    def current() -> Any:
        nonlocal channel
        if not getattr(channel, "is_open", True):
            _close_channel(channel)
            channel = connection.channel()
        return channel

    try:
        yield current
    finally:
        _close_channel(channel)


def _close_channel(channel: Any) -> None:
    try:
        channel.close()
    except Exception:
        pass


@mitigate_connection_reset_error()
def job_queue_latency(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
) -> float:
    queue_names = normalize_queues(*queues, allow_empty=False)
    app, url, followed = _sample_app(broker_url, celery_app)

    with _connection(app, url, followed=followed) as connection:
        with _channels(connection) as channel_for:
            channel = channel_for()
            if hasattr(channel, "_size"):
                return float(
                    max(
                        _job_queue_latency_redis(channel, queue)
                        for queue in queue_names
                    )
                )
            return float(
                max(
                    _job_queue_latency_rabbitmq(channel_for(), queue)
                    for queue in queue_names
                )
            )


async def async_job_queue_latency(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
) -> float:
    return await asyncio.to_thread(
        job_queue_latency, *queues, broker_url=broker_url, celery_app=celery_app
    )


@mitigate_connection_reset_error()
def job_queue_size(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
    skip_working: bool = False,
) -> int:
    queue_names = normalize_queues(*queues, allow_empty=False)
    app, url, followed = _sample_app(broker_url, celery_app)

    with _connection(app, url, followed=followed) as connection:
        with _channels(connection) as channel_for:
            size = _job_queue_size_broker(app, channel_for, queue_names)

    if skip_working:
        return size
    return size + _held_task_count(app, url, queue_names, followed=followed)


async def async_job_queue_size(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
    skip_working: bool = False,
) -> int:
    return await asyncio.to_thread(
        job_queue_size,
        *queues,
        broker_url=broker_url,
        celery_app=celery_app,
        skip_working=skip_working,
    )


def job_queue_working(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
) -> int:
    queue_names = normalize_queues(*queues, allow_empty=False)
    app, url, followed = _sample_app(broker_url, celery_app)
    return _held_task_count(app, url, queue_names, followed=followed)


async def async_job_queue_working(
    *queues: QueueName,
    broker_url: str | None = None,
    celery_app: "Celery | None" = None,
) -> int:
    return await asyncio.to_thread(
        job_queue_working, *queues, broker_url=broker_url, celery_app=celery_app
    )


def _sample_app(
    broker_url: str | None, celery_app: "Celery | None"
) -> tuple[Any, str | None, bool]:
    if celery_app is not None and broker_url is not None:
        raise ValueError(
            "Cannot specify both 'celery_app' and 'broker_url'. "
            "Use 'celery_app' to pass your configured Celery app (recommended for priority queues), "
            "or 'broker_url' for simple setups."
        )
    if celery_app is None:
        url = _resolve_broker_url(broker_url)
        return _owned_celery_app(url), url, False
    if isinstance(celery_app, _FollowedApp):
        return celery_app.app, None, True
    return celery_app, None, False


@before_task_publish.connect
def run_at_header_signal(
    sender: Any = None,
    headers: Any = None,
    body: Any = None,
    properties: Any = None,
    **kwargs: Any,
) -> None:
    if headers is None:
        return

    try:
        eta = headers.get("eta") or (
            body.get("eta") if isinstance(body, dict) else None
        )
        headers["run_at"] = eta or datetime.now(UTC).isoformat()
    except Exception:
        pass


def _list_key(channel: Any, queue: str) -> str:
    if "LRANGE" in getattr(channel.client, "PREFIXED_SIMPLE_COMMANDS", ()):
        return queue
    prefix = getattr(channel, "global_keyprefix", None) or ""
    return f"{prefix}{queue}"


def _job_queue_latency_redis(channel: Any, queue: str) -> float:
    return max(
        _redis_list_latency(channel, channel._q_for_pri(queue, priority))
        for priority in channel.priority_steps
    )


def _redis_list_latency(channel: Any, key: str) -> float:
    name = _list_key(channel, key)
    now = time.time()
    seen, size = 0, 1
    while seen < _DUE_SCAN_LIMIT:
        chunk = channel.client.lrange(name, -(seen + size), -(seen + 1))
        for raw in reversed(chunk):
            latency = _due_latency(_redis_run_at(raw), now)
            if latency is not None:
                return latency
        if len(chunk) < size:
            break
        seen += size
        size = _DUE_SCAN_CHUNK
    return 0.0


def _redis_run_at(raw: bytes | str) -> Any:
    try:
        return json.loads(_as_str(raw)).get("headers", {}).get("run_at")
    except Exception:
        return None


def _due_latency(run_at: Any, now: float) -> float | None:
    if not run_at:
        return None
    try:
        parsed = parse(run_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        at = parsed.timestamp()
    except Exception:
        return None
    if at > now:
        return None
    return now - at


def _as_str(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _resolve_broker_url(broker_url: str | None) -> str:
    explicit = env.clean(broker_url)
    if explicit:
        return explicit

    for key in (
        "CELERY_BROKER_URL",
        "AMQP_URL",
        "RABBITMQ_URL",
        "RABBITMQ_BIGWIG_URL",
        "CLOUDAMQP_URL",
        "REDIS_TLS_URL",
        "REDIS_URL",
        "REDISTOGO_URL",
        "REDISCLOUD_URL",
        "OPENREDIS_URL",
    ):
        value = env.get(key)
        if value:
            return value

    return "amqp://guest:guest@localhost:5672"


def _job_queue_latency_rabbitmq(channel: Any, queue: str) -> float:
    tags: list[int] = []
    failed = False
    try:
        return _rabbitmq_due_latency(channel, queue, tags)
    except ChannelError as error:
        if rabbitmq_queue_missing(error, queue):
            return 0.0
        failed = True
        raise
    except BaseException:
        failed = True
        raise
    finally:
        return_error: BaseException | None = None
        for tag in tags:
            try:
                _return_to_queue(channel, tag)
            except BaseException as error:
                if return_error is None:
                    return_error = error
        if return_error is not None and not failed:
            raise return_error


def _rabbitmq_due_latency(channel: Any, queue: str, tags: list[int]) -> float:
    now = time.time()
    for _ in range(_DUE_PEEK_LIMIT):
        message = channel.basic_get(queue)
        if message is None:
            return 0.0
        tags.append(message.delivery_tag)
        try:
            run_at = message.headers.get("run_at")
        except Exception:
            run_at = None
        latency = _due_latency(run_at, now)
        if latency is not None:
            return latency
    return 0.0


def _return_to_queue(channel: Any, delivery_tag: int) -> None:
    channel.send_method(amqp_spec.Basic.Nack, "Lbb", (delivery_tag, False, True))


def _job_queue_size_broker(
    app: Any, channel_for: Callable[[], Any], queues: set[str] | tuple[str, ...]
) -> int:
    channel = channel_for()
    if hasattr(channel, "_size"):
        return sum(channel._size(queue) for queue in queues)
    queue_args = _get_queue_arguments_from_app(app, queues)
    return sum(
        _job_queue_size_rabbitmq(channel_for(), queue, queue_args.get(queue))
        for queue in queues
    )


def _job_queue_size_rabbitmq(channel: Any, queue: str, arguments: Any = None) -> int:
    try:
        return channel.queue_declare(
            queue=queue, passive=True, arguments=arguments
        ).message_count
    except ChannelError as error:
        if rabbitmq_queue_missing(error, queue):
            return 0
        raise


class _HeldTasks:
    def __init__(
        self, key: object, app: Any, url: str | None, *, followed: bool = False
    ) -> None:
        self._key = key
        self._app = app
        self._url = url
        self._followed = followed
        self._counts: dict[str, int] | None = None
        self._counted_at = 0.0
        self._started_at = self._asked_at = time.monotonic()
        self._error: str | None = None
        self.thread = threading.Thread(
            target=self._run, name="hirefire-celery-held-tasks", daemon=True
        )
        if url is not None:
            app.control.mailbox.producer_pool = None

    def count(self, queues: set[str]) -> int:
        now = time.monotonic()
        self._asked_at = now
        if self._counts is not None:
            if now - self._counted_at <= _HELD_TASKS_MAX_AGE:
                return sum(self._counts.get(queue, 0) for queue in queues)
        elif self._error is None and now - self._started_at <= _HELD_TASKS_MAX_AGE:
            raise SampleNotReadyError(_HELD_TASKS_NOT_READY)
        reason = f" The last refresh raised {self._error}." if self._error else ""
        raise SampleIncompleteError(
            "Celery has no recent count of the tasks its workers hold." + reason
        )

    def _run(self) -> None:
        while True:
            started = time.monotonic()
            self._refresh()
            elapsed = time.monotonic() - started
            threading.Event().wait(max(0.0, _HELD_TASKS_REFRESH_INTERVAL - elapsed))
            with _held_tasks_lock:
                if _held_tasks.get(self._key) is not self:
                    return
                if time.monotonic() - self._asked_at >= _HELD_TASKS_IDLE_TIMEOUT:
                    del _held_tasks[self._key]
                    return

    def _refresh(self) -> None:
        try:
            counts = _inspect_held_tasks(self._app, self._url, followed=self._followed)
        except Exception as error:
            with _held_tasks_lock:
                self._error = format_error(error)
            return
        with _held_tasks_lock:
            self._counts = counts
            self._counted_at = time.monotonic()
            self._error = None


def _held_task_count(
    app: Any, url: str | None, queues: set[str], *, followed: bool = False
) -> int:
    key: object = (
        url if url is not None else (("followed", id(app)) if followed else id(app))
    )
    with _held_tasks_lock:
        held = _held_tasks.get(key)
        if held is not None and held.thread.is_alive():
            return held.count(queues)
        held = _held_tasks[key] = _HeldTasks(key, app, url, followed=followed)
        held.thread.start()

    from hirefire_resource.hirefire import HireFire

    safe_log(
        HireFire.configuration.logger,
        "info",
        "[HireFire] Counting the tasks Celery workers hold. "
        "Samples that need the count start when the first count arrives.",
    )
    raise SampleNotReadyError(_HELD_TASKS_NOT_READY)


def _inspect_held_tasks(
    app: Any, url: str | None, *, followed: bool = False
) -> dict[str, int]:
    owned = url is not None
    earlier = set() if owned else set(app.control.mailbox.unclaimed)
    with _connection(app, url, followed=followed) as connection:
        budgeted = _BudgetedConnection(connection)
        inspect = app.control.inspect(
            timeout=_HELD_TASKS_INSPECT_TIMEOUT, connection=budgeted
        )
        try:
            collections = [
                budgeted.within_budget(call)
                for call in (inspect.active, inspect.reserved)
            ]
        finally:
            unclaimed = app.control.mailbox.unclaimed
            if owned:
                unclaimed.clear()
            else:
                for ticket in set(unclaimed) - earlier:
                    unclaimed.pop(ticket, None)

    counts: dict[str, int] = {}
    for collection in collections:
        if collection is None:
            continue
        for tasks in collection.values():
            if not isinstance(tasks, list):
                continue
            for task in tasks:
                queue = _held_task_queue(task)
                if queue is not None:
                    counts[queue] = counts.get(queue, 0) + 1
    return counts


class _BudgetedConnection:
    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._ends = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def within_budget(self, call: Callable[[], Any]) -> Any:
        self._ends = time.monotonic() + _HELD_TASKS_INSPECT_BUDGET
        return call()

    def drain_events(self, **kwargs: Any) -> Any:
        if time.monotonic() >= self._ends:
            raise TimeoutError()
        return self._connection.drain_events(**kwargs)


def _held_task_queue(task: Any) -> str | None:
    try:
        queue = task["delivery_info"]["routing_key"]
    except Exception:
        return None
    if not isinstance(queue, str):
        return None
    return _DELAYED_DELIVERY_PREFIX.sub("", queue, count=1)


def _host_apps() -> list[Any]:
    try:
        from celery import _state

        default = _state.default_app
        registered = _registered_apps(_state)
    except Exception:
        return []
    apps = [
        app
        for app in registered
        if app not in _owned_apps and not _is_fallback_app(app, default)
    ]
    return [default] if default in apps else apps


def _registered_apps(state: Any) -> tuple[Any, ...]:
    try:
        return tuple(state._get_active_apps())
    except RuntimeError:
        return tuple(state._get_active_apps())


def _is_fallback_app(app: Any, default: Any) -> bool:
    return app is default and app.main == "default" and not app.set_as_current


def plan_connection_options() -> dict[str, Any]:
    url = env.get("HIREFIRE_CELERY_BROKER_URL")
    if url:
        return {"broker_url": url}
    apps = _host_apps()
    if len(apps) != 1:
        return {}
    return {"celery_app": _FollowedApp(apps[0])}


def plan_source(
    broker_url: str | None = None, celery_app: "Celery | None" = None
) -> str:
    if celery_app is not None:
        name = f" {quote(celery_app.main)}" if celery_app.main else ""
        return f"the Celery app{name} of this process"
    source = address(_resolve_broker_url(broker_url))
    count = len(_host_apps())
    if count > 1 and not broker_url:
        return (
            f"{source} from the environment, since this process has {count} Celery apps"
        )
    return source
