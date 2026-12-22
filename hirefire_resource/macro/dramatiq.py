import asyncio
import copy
import json
import sys
import time
from typing import Any

from hirefire_resource import env
from hirefire_resource._types import QueueName
from hirefire_resource.errors import MissingQueueError
from hirefire_resource.log import address
from hirefire_resource.macro.helpers.rabbitmq import rabbitmq_queue_missing
from hirefire_resource.macro.helpers.redis import redis_tls_options
from hirefire_resource.plan import hooks as _plan_hooks
from hirefire_resource.utility import normalize_queues

__all__ = [
    "async_job_queue_latency",
    "async_job_queue_size",
    "job_queue_latency",
    "job_queue_size",
]

plan_options = _plan_hooks.plan_options
supports_plan_strategy = _plan_hooks.supports_plan_strategy
release = _plan_hooks.release

_HMGET_BATCH = 200
_DEFAULT_NAMESPACE = "dramatiq"
_AMQP_SCHEMES = ("amqp://", "amqps://")
_REDIS_SCHEMES = ("redis://", "rediss://")
_SAMPLE_REDIS_TIMEOUT = 5.0
_SAMPLE_AMQP_TIMEOUT = 5.0
_DQ_WALK_LIMIT = 2000
_MILLISECONDS_LIMIT = 2**63
ENQUEUED_AT = "hirefire_enqueued_at"

_dq_wave: dict[tuple[object, str, str], tuple[int, int | None]] | None = None


def before_sample_job_queues() -> object:
    global _dq_wave
    _dq_wave = {}
    return True


def after_sample_job_queues(token: object = None) -> None:
    global _dq_wave
    _dq_wave = None


def reinit_after_fork() -> None:
    global _dq_wave
    _dq_wave = None
    attach()


try:
    import redis
except ImportError:
    redis = None


try:
    from dramatiq.middleware import Middleware
except ImportError:
    Middleware = object


class EnqueueTime(Middleware):
    def before_enqueue(self, broker: Any, message: Any, delay: Any) -> None:
        if delay is None:
            try:
                message.options[ENQUEUED_AT] = _now_ms()
            except Exception:
                pass


def _app_broker() -> Any:
    return getattr(sys.modules.get("dramatiq.broker"), "global_broker", None)


def attach() -> None:
    broker = _app_broker()
    if broker is None:
        return
    if not any(isinstance(item, EnqueueTime) for item in broker.middleware):
        broker.add_middleware(EnqueueTime())


try:
    import pika
    from pika.exceptions import AMQPChannelError, AMQPConnectionError

    PIKA_AVAILABLE = True
except ImportError:
    pika = None

    class AMQPChannelError(Exception):  # type: ignore[no-redef]
        pass

    class AMQPConnectionError(Exception):  # type: ignore[no-redef]
        pass

    PIKA_AVAILABLE = False


def job_queue_size(
    *queues: QueueName,
    broker_url: str | None = None,
    broker: object | None = None,
    namespace: str | None = None,
) -> int:
    queue_names = _canonical_queues(*queues)
    resolved: dict[str, Any] | None = None
    try:
        resolved = _resolve_connection(
            broker_url=broker_url, broker=broker, namespace=namespace
        )
        if resolved["kind"] == "redis":
            return _redis_job_queue_size(
                resolved["client"],
                queue_names,
                resolved["namespace"],
                resolved["identity"],
            )
        return _rabbitmq_job_queue_size(resolved["connection"], queue_names)
    finally:
        if resolved is not None:
            _close_resolved(resolved)


async def async_job_queue_size(
    *queues: QueueName,
    broker_url: str | None = None,
    broker: object | None = None,
    namespace: str | None = None,
) -> int:
    return await asyncio.to_thread(
        job_queue_size,
        *queues,
        broker_url=broker_url,
        broker=broker,
        namespace=namespace,
    )


def job_queue_latency(
    *queues: QueueName,
    broker_url: str | None = None,
    broker: object | None = None,
    namespace: str | None = None,
) -> float:
    queue_names = _canonical_queues(*queues)
    resolved: dict[str, Any] | None = None
    try:
        resolved = _resolve_connection(
            broker_url=broker_url, broker=broker, namespace=namespace
        )
        if resolved["kind"] == "redis":
            return _redis_job_queue_latency(
                resolved["client"],
                queue_names,
                resolved["namespace"],
                resolved["identity"],
            )
        return _rabbitmq_job_queue_latency(resolved["connection"], queue_names)
    finally:
        if resolved is not None:
            _close_resolved(resolved)


async def async_job_queue_latency(
    *queues: QueueName,
    broker_url: str | None = None,
    broker: object | None = None,
    namespace: str | None = None,
) -> float:
    return await asyncio.to_thread(
        job_queue_latency,
        *queues,
        broker_url=broker_url,
        broker=broker,
        namespace=namespace,
    )


def plan_connection_options() -> dict[str, Any]:
    out: dict[str, Any] = {}
    url = env.get("HIREFIRE_DRAMATIQ_URL")
    broker = _app_broker()
    if url:
        out["broker_url"] = url
    elif _is_redis_broker(broker) or _is_rabbitmq_broker(broker):
        out["broker"] = broker
    return out


def plan_source(
    broker_url: str | None = None,
    broker: object | None = None,
    namespace: str | None = None,
) -> str:
    if broker is not None:
        return f"the {type(broker).__name__} of the app"
    return address(_resolve_broker_url(broker_url))


def queues_required() -> bool:
    return True


def _canonical_queues(*queues: QueueName) -> set[str]:
    names = normalize_queues(*queues, allow_empty=False)
    canonical = {base for name in names if (base := _canonical_queue_name(name))}
    if not canonical:
        raise MissingQueueError()
    return canonical


def _canonical_queue_name(name: str) -> str:
    if name.endswith((".DQ", ".XQ")):
        return name[:-3]
    return name


def _resolve_broker_url(broker_url: str | None) -> str:
    explicit = env.clean(broker_url)
    if explicit:
        return explicit

    for key in (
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

    if PIKA_AVAILABLE:
        return "amqp://guest:guest@localhost:5672"
    return "redis://localhost:6379/0"


def _resolve_namespace(namespace: str | None, broker: object | None) -> str:
    if namespace is not None and str(namespace).strip():
        return str(namespace).strip()
    if broker is not None:
        broker_ns = getattr(broker, "namespace", None)
        if broker_ns is not None and str(broker_ns).strip():
            return str(broker_ns).strip()

    env_ns = env.get("HIREFIRE_DRAMATIQ_NAMESPACE")
    if env_ns:
        return env_ns
    return _DEFAULT_NAMESPACE


def _is_redis_broker(broker: object) -> bool:
    return _is_dramatiq_broker(broker, "RedisBroker")


def _is_rabbitmq_broker(broker: object) -> bool:
    return _is_dramatiq_broker(broker, "RabbitmqBroker")


def _is_dramatiq_broker(broker: object, name: str) -> bool:
    return any(
        cls.__name__ == name and cls.__module__.startswith("dramatiq")
        for cls in type(broker).__mro__
    )


def _url_kind(url: str) -> str:
    lower = url.lower()
    if lower.startswith(_AMQP_SCHEMES):
        return "rabbitmq"
    if lower.startswith(_REDIS_SCHEMES):
        return "redis"
    if "amqp" in lower.partition(":")[0]:
        return "rabbitmq"
    return "redis"


def _resolve_connection(
    *,
    broker_url: str | None,
    broker: object | None,
    namespace: str | None,
) -> dict[str, Any]:
    if broker is not None and broker_url is not None:
        raise ValueError(
            "Cannot specify both 'broker' and 'broker_url'. "
            "Use 'broker' to pass your configured Dramatiq broker, "
            "or 'broker_url' for simple setups."
        )

    if broker is not None:
        return _connection_of_broker(broker, namespace)
    return _connection_of_url(_resolve_broker_url(broker_url), namespace)


def _connection_of_broker(broker: object, namespace: str | None) -> dict[str, Any]:
    if _is_redis_broker(broker):
        client = getattr(broker, "client", None)
        if client is None:
            raise ValueError("Dramatiq RedisBroker has no client")
        return _redis_connection(
            client,
            owned=False,
            namespace=_resolve_namespace(namespace, broker),
            identity=id(client),
        )
    if _is_rabbitmq_broker(broker):
        parameters = getattr(broker, "parameters", None)
        if parameters is None or pika is None:
            raise ValueError(
                "Dramatiq RabbitmqBroker requires pika and connection parameters"
            )
        return _rabbitmq_connection(_sample_pika_parameters(source=parameters))
    raise ValueError(
        "Unsupported Dramatiq broker type "
        f"{type(broker).__module__}.{type(broker).__name__}. "
        "Expected RedisBroker or RabbitmqBroker."
    )


def _connection_of_url(url: str, namespace: str | None) -> dict[str, Any]:
    if _url_kind(url) == "redis":
        if redis is None:
            raise RuntimeError("redis package is required for Dramatiq Redis sampling")
        try:
            client = redis.Redis.from_url(
                url,
                socket_timeout=_SAMPLE_REDIS_TIMEOUT,
                socket_connect_timeout=_SAMPLE_REDIS_TIMEOUT,
                **redis_tls_options(url),
            )
        except ValueError:
            raise ValueError(f"Invalid Redis URL: {address(url)}") from None
        return _redis_connection(
            client,
            owned=True,
            namespace=_resolve_namespace(namespace, None),
            identity=url,
        )

    if pika is None:
        raise RuntimeError("pika package is required for Dramatiq RabbitMQ sampling")
    return _rabbitmq_connection(_sample_pika_parameters(url=url))


def _redis_connection(
    client: Any, *, owned: bool, namespace: str, identity: object
) -> dict[str, Any]:
    return {
        "kind": "redis",
        "client": client,
        "owned": owned,
        "namespace": namespace,
        "connection": None,
        "identity": identity,
    }


def _rabbitmq_connection(parameters: Any) -> dict[str, Any]:
    return {
        "kind": "rabbitmq",
        "connection": _open_pika(parameters),
        "owned": True,
        "client": None,
        "namespace": _DEFAULT_NAMESPACE,
    }


def _open_pika(parameters: Any) -> Any:
    if hasattr(pika, "BlockingConnection"):
        return pika.BlockingConnection(parameters=parameters)
    candidates = parameters if isinstance(parameters, (list, tuple)) else [parameters]
    error: Exception | None = None
    for candidate in candidates:
        try:
            return pika.Connection(candidate, timeout=_SAMPLE_AMQP_TIMEOUT)
        except (AMQPConnectionError, OSError) as failure:
            error = failure
    raise error or AMQPConnectionError("no connection parameters")


def _rpc() -> dict[str, float]:
    if hasattr(pika, "BlockingConnection"):
        return {}
    return {"timeout": _SAMPLE_AMQP_TIMEOUT}


def _sample_pika_parameters(
    *, url: str | None = None, source: Any | None = None
) -> Any:
    if source is not None:
        if isinstance(source, (list, tuple)):
            return [_bound_pika_parameters(copy.copy(item)) for item in source]
        return _bound_pika_parameters(copy.copy(source))
    try:
        parameters = pika.URLParameters(url)
    except ValueError:
        raise ValueError(f"Invalid AMQP URL: {address(url or '')}") from None
    return _bound_pika_parameters(parameters)


def _bound_pika_parameters(parameters: Any) -> Any:
    parameters.socket_timeout = _SAMPLE_AMQP_TIMEOUT
    parameters.stack_timeout = _SAMPLE_AMQP_TIMEOUT
    parameters.blocked_connection_timeout = _SAMPLE_AMQP_TIMEOUT
    parameters.connection_attempts = 1
    parameters.retry_delay = 0
    return parameters


def _close_resolved(resolved: dict[str, Any]) -> None:
    if not resolved.get("owned"):
        return
    client = resolved.get("client")
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
    connection = resolved.get("connection")
    if connection is not None:
        try:
            if connection.is_open:
                connection.close(**_rpc())
        except Exception:
            pass


def _now_ms() -> int:
    return int(time.time() * 1000)


def _decode_message(body: bytes | str | None) -> Any | None:
    if body is None:
        return None
    try:
        raw = body if isinstance(body, (bytes, bytearray)) else body.encode("utf-8")
    except Exception:
        return None
    try:
        from dramatiq.message import Message

        return Message.decode(raw)
    except Exception:
        try:
            return json.loads(raw)
        except Exception:
            return None


def _message_enqueued_ms(message: Any) -> int | None:
    enqueued = _milliseconds(_message_options(message).get(ENQUEUED_AT))
    if enqueued is not None:
        return enqueued
    if isinstance(message, dict):
        return _milliseconds(message.get("message_timestamp"))
    return _milliseconds(getattr(message, "message_timestamp", None))


def _message_eta_ms(message: Any) -> int | None:
    return _milliseconds(_message_options(message).get("eta"))


def _message_options(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        options = message.get("options")
    else:
        options = getattr(message, "options", None)
    return options if isinstance(options, dict) else {}


def _milliseconds(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if abs(number) < _MILLISECONDS_LIMIT else None


def _redis_job_queue_size(
    client: Any, queues: set[str], namespace: str, identity: object
) -> int:
    now_ms = _now_ms()
    total = 0
    for queue in queues:
        total += int(client.llen(f"{namespace}:{queue}") or 0)
        due_count, _earliest = _redis_dq_stats(
            client, namespace, queue, now_ms, identity
        )
        total += due_count
    return total


def _redis_job_queue_latency(
    client: Any, queues: set[str], namespace: str, identity: object
) -> float:
    now_ms = _now_ms()
    max_lat = 0.0
    for queue in queues:
        mid = client.lindex(f"{namespace}:{queue}", 0)
        if mid:
            body = client.hget(f"{namespace}:{queue}.msgs", mid)
            ts = _message_enqueued_ms(_decode_message(body))
            if ts is not None:
                max_lat = max(max_lat, max(0.0, (now_ms - ts) / 1000.0))

        _due_count, earliest_due = _redis_dq_stats(
            client, namespace, queue, now_ms, identity
        )
        if earliest_due is not None:
            max_lat = max(max_lat, max(0.0, (now_ms - earliest_due) / 1000.0))
    return max_lat


def _redis_dq_stats(
    client: Any, namespace: str, queue: str, now_ms: int, identity: object
) -> tuple[int, int | None]:
    cache_key = (identity, namespace, queue)
    wave = _dq_wave
    if wave is not None and cache_key in wave:
        return wave[cache_key]

    ids = client.lrange(f"{namespace}:{queue}.DQ", 0, _DQ_WALK_LIMIT - 1)
    due_count = 0
    earliest: int | None = None
    if ids:
        msgs_key = f"{namespace}:{queue}.DQ.msgs"
        for offset in range(0, len(ids), _HMGET_BATCH):
            batch = ids[offset : offset + _HMGET_BATCH]
            bodies = client.hmget(msgs_key, *batch)
            for body in bodies:
                eta = _message_eta_ms(_decode_message(body))
                if eta is None or eta > now_ms:
                    continue
                due_count += 1
                if earliest is None or eta < earliest:
                    earliest = eta

    stats = (due_count, earliest)
    if wave is not None:
        wave[cache_key] = stats
    return stats


def _rabbitmq_job_queue_size(connection: Any, queues: set[str]) -> int:
    channel = connection.channel(**_rpc())
    total = 0
    for queue in queues:
        count, channel = _rabbitmq_ready_count(connection, channel, queue)
        total += count
    return total


def _rabbitmq_ready_count(connection: Any, channel: Any, queue: str) -> tuple[int, Any]:
    if channel.is_closed:
        channel = connection.channel(**_rpc())
    try:
        result = channel.queue_declare(queue=queue, passive=True, **_rpc())
        return int(result.method.message_count), channel
    except AMQPChannelError as error:
        if rabbitmq_queue_missing(error, queue):
            return 0, channel
        raise


def _rabbitmq_job_queue_latency(connection: Any, queues: set[str]) -> float:
    channel = connection.channel(**_rpc())
    now_ms = _now_ms()
    max_lat = 0.0
    for queue in queues:
        latency, channel = _rabbitmq_queue_latency(connection, channel, queue, now_ms)
        max_lat = max(max_lat, latency)
    return max_lat


def _rabbitmq_queue_latency(
    connection: Any, channel: Any, queue: str, now_ms: int
) -> tuple[float, Any]:
    if channel.is_closed:
        channel = connection.channel(**_rpc())
    try:
        method, _properties, body = channel.basic_get(queue, auto_ack=False, **_rpc())
    except AMQPChannelError as error:
        if rabbitmq_queue_missing(error, queue):
            return 0.0, channel
        raise

    if method is None:
        return 0.0, channel

    latency = 0.0
    try:
        ts = _message_enqueued_ms(_decode_message(body))
        if ts is not None:
            latency = max(0.0, (now_ms - ts) / 1000.0)
    finally:
        try:
            channel.basic_nack(method.delivery_tag, requeue=True)
        except Exception:
            pass
    return latency, channel
