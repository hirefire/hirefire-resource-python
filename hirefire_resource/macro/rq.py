import asyncio
import sys
import time
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import redis

from hirefire_resource import env
from hirefire_resource._types import QueueName
from hirefire_resource.log import address
from hirefire_resource.macro.helpers.redis import redis_tls_options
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
attach = _plan_hooks.attach
reinit_after_fork = _plan_hooks.reinit_after_fork
supports_plan_strategy = _plan_hooks.supports_plan_strategy
queues_required = _plan_hooks.queues_required
release = _plan_hooks.release

_SAMPLE_REDIS_TIMEOUT = 5.0
_PLAN_OPTION_SCHEMA = {JQS: {"skip_working": "boolean"}}


def plan_options(strategy: object, options: object) -> dict[str, Any]:
    return _plan_hooks.extract_plan_options(strategy, options, _PLAN_OPTION_SCHEMA)


def _resolve_redis_url(redis_url: str | None) -> str:
    return (
        env.clean(redis_url)
        or env.get("REDIS_TLS_URL")
        or env.get("REDIS_URL")
        or env.get("REDISTOGO_URL")
        or env.get("REDISCLOUD_URL")
        or env.get("OPENREDIS_URL")
        or "redis://localhost:6379/0"
    )


def _open_redis(redis_url: str) -> redis.Redis:
    try:
        return redis.Redis.from_url(
            redis_url,
            socket_timeout=_SAMPLE_REDIS_TIMEOUT,
            socket_connect_timeout=_SAMPLE_REDIS_TIMEOUT,
            **redis_tls_options(redis_url),
        )
    except ValueError:
        raise ValueError(f"Invalid Redis URL: {address(redis_url)}") from None


def job_queue_latency(*queues: QueueName, redis_url: str | None = None) -> float:
    redis_url = _resolve_redis_url(redis_url)

    redis_client = _open_redis(redis_url)
    try:
        prefix = _key_prefix()
        queue_names = normalize_queues(*queues, allow_empty=True)
        if not queue_names:
            queue_names = _registered_queue_names(redis_client, prefix)
        if not queue_names:
            return 0.0

        pipeline = redis_client.pipeline()
        current_time = time.time()

        for queue in queue_names:
            pipeline.lindex(f"{prefix}:queue:{queue}", 0)
            pipeline.zrangebyscore(
                f"{prefix}:scheduled:{queue}",
                "-inf",
                current_time,
                withscores=True,
                start=0,
                num=1,
            )

        job_ids = pipeline.execute()

        live_job_ids = [job_id for job_id in job_ids[::2] if job_id]
        if live_job_ids:
            for job_id in live_job_ids:
                pipeline.hget(f"{prefix}:job:{_as_str(job_id)}", "enqueued_at")
            enqueued_at_times = pipeline.execute()
        else:
            enqueued_at_times = []

        max_latency = 0.0

        for enqueued_at in enqueued_at_times:
            if not enqueued_at:
                continue
            enqueued_unix = _iso_to_unix(_as_str(enqueued_at))
            if enqueued_unix is None:
                continue
            latency = current_time - enqueued_unix
            max_latency = max(max_latency, latency)

        for job_data in job_ids[1::2]:
            if job_data:
                _job_id, score = job_data[0]
                max_latency = max(max_latency, current_time - score)

        return max_latency
    finally:
        redis_client.close()


async def async_job_queue_latency(
    *queues: QueueName, redis_url: str | None = None
) -> float:
    return await asyncio.to_thread(job_queue_latency, *queues, redis_url=redis_url)


def job_queue_size(
    *queues: QueueName, redis_url: str | None = None, skip_working: bool = False
) -> int:
    redis_url = _resolve_redis_url(redis_url)

    redis_client = _open_redis(redis_url)
    try:
        prefix = _key_prefix()
        queue_names = normalize_queues(*queues, allow_empty=True)
        if not queue_names:
            queue_names = _registered_queue_names(redis_client, prefix)
        if not queue_names:
            return 0

        pipeline = redis_client.pipeline()
        current_time = time.time()

        for queue in queue_names:
            pipeline.llen(f"{prefix}:queue:{queue}")
            pipeline.zcount(f"{prefix}:scheduled:{queue}", "-inf", current_time)
            if not skip_working:
                _count_working(pipeline, prefix, queue, current_time)

        job_counts = pipeline.execute()
        return sum(job_counts)
    finally:
        redis_client.close()


async def async_job_queue_size(
    *queues: QueueName, redis_url: str | None = None, skip_working: bool = False
) -> int:
    return await asyncio.to_thread(
        job_queue_size, *queues, redis_url=redis_url, skip_working=skip_working
    )


def job_queue_working(*queues: QueueName, redis_url: str | None = None) -> int:
    redis_url = _resolve_redis_url(redis_url)

    redis_client = _open_redis(redis_url)
    try:
        prefix = _key_prefix()
        queue_names = normalize_queues(*queues, allow_empty=True)
        if not queue_names:
            queue_names = _registered_queue_names(redis_client, prefix)
        if not queue_names:
            return 0

        pipeline = redis_client.pipeline()
        current_time = time.time()

        for queue in queue_names:
            _count_working(pipeline, prefix, queue, current_time)

        return sum(pipeline.execute())
    finally:
        redis_client.close()


async def async_job_queue_working(
    *queues: QueueName, redis_url: str | None = None
) -> int:
    return await asyncio.to_thread(job_queue_working, *queues, redis_url=redis_url)


def _installed_rq_reads_key_prefix() -> bool:
    try:
        return not version("rq").startswith(("0.", "1.", "2."))
    except PackageNotFoundError:
        return True


_INSTALLED_RQ_READS_KEY_PREFIX = _installed_rq_reads_key_prefix()


def _key_prefix() -> str:
    defaults = sys.modules.get("rq.defaults")
    if defaults is not None:
        return getattr(defaults, "RQ_KEY_PREFIX", "rq")
    if not _INSTALLED_RQ_READS_KEY_PREFIX:
        return "rq"
    return env.get("RQ_KEY_PREFIX") or "rq"


def _count_working(pipeline: Any, prefix: str, queue: str, now: float) -> None:
    pipeline.zcount(f"{prefix}:wip:{queue}", f"({int(now)}", "+inf")


def _registered_queue_names(redis_client: redis.Redis, prefix: str) -> set[str]:
    queue_key_prefix = f"{prefix}:queue:"
    names: set[str] = set()
    for key in redis_client.smembers(f"{prefix}:queues"):
        key_str = _as_str(key)
        if key_str.startswith(queue_key_prefix):
            names.add(key_str[len(queue_key_prefix) :])
    return names


def _as_str(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _iso_to_unix(iso_time: str) -> float | None:
    try:
        dt = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
        return float(dt.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def plan_connection_options() -> dict[str, Any]:
    url = env.get("HIREFIRE_RQ_URL")
    return {"redis_url": url} if url else {}


def plan_source(redis_url: str | None = None) -> str:
    return address(_resolve_redis_url(redis_url))
