import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError

import pytest
import rq
from freezegun import freeze_time
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Queue, SimpleWorker, Worker
from rq.registry import StartedJobRegistry

from hirefire_resource import HireFire, plan
from hirefire_resource.macro import rq as macro
from hirefire_resource.macro.rq import (
    _open_redis,
    _resolve_redis_url,
    async_job_queue_latency,
    async_job_queue_size,
    async_job_queue_working,
    job_queue_latency,
    job_queue_size,
    job_queue_working,
)
from hirefire_resource.plan import hooks
from tests.helpers import (
    HIREFIRE_TOKEN,
    assert_float_seconds,
    assert_integer_count,
    missing_public_names,
    sample_plan,
    wait_until,
)

redis_url = f"redis://127.0.0.1:{os.environ.get('REDIS_PORT', '6379')}/0"


def test_library_loaded_is_true_when_rq_package_is_imported():
    assert plan.load_macro("rq") is not None
    assert plan.any_library_loaded()


@pytest.fixture(autouse=True)
def clear_redis():
    client = Redis.from_url(redis_url)
    try:
        client.flushdb()
    finally:
        client.close()


def test_job_queue_latency_default_redis_url(monkeypatch):
    monkeypatch.setenv("REDIS_URL", redis_url)
    assert job_queue_latency("test_default_redis_url") == 0


def test_job_queue_latency_without_jobs():
    latency = job_queue_latency(redis_url=redis_url)
    assert_float_seconds(latency)
    assert latency == 0


def test_job_queue_latency_with_jobs():
    default = Queue("default", connection=Redis.from_url(redis_url))
    critical = Queue("critical", connection=Redis.from_url(redis_url))

    with freeze_time(datetime.fromtimestamp(time.time() - 200, UTC)):
        default.enqueue("my_function")

    with freeze_time(datetime.fromtimestamp(time.time() - 100, UTC)):
        critical.enqueue("my_function")

    latency = job_queue_latency(redis_url=redis_url)
    assert_float_seconds(latency)
    assert latency == pytest.approx(200, abs=10)
    assert job_queue_latency("default", redis_url=redis_url) == pytest.approx(
        200, abs=10
    )
    assert job_queue_latency("critical", redis_url=redis_url) == pytest.approx(
        100, abs=10
    )
    assert job_queue_latency(
        "default", "critical", redis_url=redis_url
    ) == pytest.approx(200, abs=10)


def test_job_queue_latency_with_scheduled_jobs():
    default = Queue("default", connection=Redis.from_url(redis_url))
    default.enqueue_at(datetime.fromtimestamp(time.time() + 150, UTC), "my_function")
    default.enqueue_at(datetime.fromtimestamp(time.time() - 450, UTC), "my_function")
    default.enqueue_at(datetime.fromtimestamp(time.time() - 300, UTC), "my_function")
    default.enqueue_at(datetime.fromtimestamp(time.time() - 150, UTC), "my_function")

    assert job_queue_latency(redis_url=redis_url) == pytest.approx(450, abs=10)
    assert job_queue_latency("default", redis_url=redis_url) == pytest.approx(
        450, abs=10
    )
    assert job_queue_latency("critical", redis_url=redis_url) == 0.0


@pytest.mark.asyncio
async def test_async_job_queue_latency():
    default = Queue("default", connection=Redis.from_url(redis_url))

    with freeze_time(datetime.fromtimestamp(time.time() - 200, UTC)):
        default.enqueue("my_function")

    assert await async_job_queue_latency(redis_url=redis_url) == pytest.approx(
        200, abs=10
    )
    assert await async_job_queue_latency(
        "default", redis_url=redis_url
    ) == pytest.approx(200, abs=10)
    assert await async_job_queue_latency("critical", redis_url=redis_url) == 0.0


def test_job_queue_size_default_redis_url(monkeypatch):
    monkeypatch.setenv("REDIS_URL", redis_url)
    assert job_queue_size("test_default_redis_url") == 0


def test_job_queue_size_without_jobs():
    size = job_queue_size(redis_url=redis_url)
    assert_integer_count(size)
    assert size == 0


def test_job_queue_size_with_jobs():
    default = Queue("default", connection=Redis.from_url(redis_url))
    critical = Queue("critical", connection=Redis.from_url(redis_url))

    default.enqueue("my_function")
    critical.enqueue("my_function")

    default.enqueue_at(datetime.fromtimestamp(time.time() - 100, UTC), "my_function")
    default.enqueue_at(datetime.fromtimestamp(time.time() + 100, UTC), "my_function")

    size = job_queue_size(redis_url=redis_url)
    assert_integer_count(size)
    assert size == 3
    assert job_queue_size("default", redis_url=redis_url) == 2
    assert job_queue_size("critical", redis_url=redis_url) == 1
    assert job_queue_size("default", "critical", redis_url=redis_url) == 3


@pytest.mark.asyncio
async def test_async_job_queue_size():
    r = Redis.from_url(redis_url)
    default = Queue("default", connection=r)
    default.enqueue("my_function")
    r.zadd("rq:wip:default", {"w1": int(time.time()) + 90})

    assert await async_job_queue_size(redis_url=redis_url) == 2
    assert await async_job_queue_size("default", redis_url=redis_url) == 2
    assert await async_job_queue_size("critical", redis_url=redis_url) == 0
    assert (
        await async_job_queue_size("default", redis_url=redis_url, skip_working=True)
        == 1
    )


def test_job_queue_size_with_decode_responses():
    default = Queue("default", connection=Redis.from_url(redis_url))
    default.enqueue("my_function")

    decode_url = (
        redis_url + ("&" if "?" in redis_url else "?") + "decode_responses=true"
    )
    assert job_queue_size(redis_url=decode_url) == 1
    assert job_queue_size("default", redis_url=decode_url) == 1


def test_job_queue_size_with_colon_in_queue_name():
    dotted = Queue("tenant:mailer", connection=Redis.from_url(redis_url))
    dotted.enqueue("my_function")
    dotted.enqueue_at(datetime.fromtimestamp(time.time() - 100, UTC), "my_function")

    assert job_queue_size("tenant:mailer", redis_url=redis_url) == 2
    assert job_queue_size(redis_url=redis_url) == 2


def test_job_queue_size_dedupes_and_trims_queue_names():
    default = Queue("default", connection=Redis.from_url(redis_url))
    default.enqueue("my_function")
    default.enqueue("my_function")

    assert job_queue_size("default", " default ", "default", redis_url=redis_url) == 2


def test_job_queue_latency_with_colon_in_queue_name():
    dotted = Queue("tenant:mailer", connection=Redis.from_url(redis_url))

    with freeze_time(datetime.fromtimestamp(time.time() - 200, UTC)):
        dotted.enqueue("my_function")

    assert job_queue_latency("tenant:mailer", redis_url=redis_url) == pytest.approx(
        200, abs=10
    )
    assert job_queue_latency(redis_url=redis_url) == pytest.approx(200, abs=10)


def test_job_queue_latency_with_decode_responses():
    default = Queue("default", connection=Redis.from_url(redis_url))

    with freeze_time(datetime.fromtimestamp(time.time() - 200, UTC)):
        default.enqueue("my_function")

    decode_url = (
        redis_url + ("&" if "?" in redis_url else "?") + "decode_responses=true"
    )
    assert job_queue_latency(redis_url=decode_url) == pytest.approx(200, abs=10)
    assert job_queue_latency("default", redis_url=decode_url) == pytest.approx(
        200, abs=10
    )


def test_job_queue_size_includes_running_jobs_by_default():
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90

    r.rpush("rq:queue:default", "live-job-1")
    r.sadd("rq:queues", "rq:queue:default", "rq:queue:mailer")
    r.zadd("rq:wip:default", {"working-1": expires_at, "working-2": expires_at})
    r.zadd("rq:wip:mailer", {"working-3": expires_at})

    size = job_queue_size("default", redis_url=redis_url)
    assert_integer_count(size)
    assert size == 3
    assert job_queue_size("mailer", redis_url=redis_url) == 1
    assert job_queue_size("default", "mailer", redis_url=redis_url) == 4
    assert job_queue_size(redis_url=redis_url) == 4


def test_job_queue_size_skip_working_counts_waiting_jobs_only():
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90

    r.rpush("rq:queue:default", "live-job-1")
    r.sadd("rq:queues", "rq:queue:default", "rq:queue:mailer")
    r.zadd("rq:wip:default", {"working-1": expires_at, "working-2": expires_at})
    r.zadd("rq:wip:mailer", {"working-3": expires_at})

    assert job_queue_size("default", redis_url=redis_url, skip_working=True) == 1
    assert job_queue_size("mailer", redis_url=redis_url, skip_working=True) == 0
    assert job_queue_size(redis_url=redis_url, skip_working=True) == 1
    assert job_queue_size("default", redis_url=redis_url, skip_working=False) == 3
    assert job_queue_size("default", redis_url=redis_url, skip_working=None) == 3


def test_job_queue_size_excludes_abandoned_and_future_scheduled():
    frozen = datetime(2026, 8, 2, 12, 0, 0, 750_000, tzinfo=UTC)
    with freeze_time(frozen):
        now = time.time()
        r = Redis.from_url(redis_url)

        r.rpush("rq:queue:default", "live-job-1")
        r.sadd("rq:queues", "rq:queue:default")
        r.zadd(
            "rq:scheduled:default",
            {
                "due-job": now - 50,
                "due-at-now": now,
                "future-job": now + 120,
            },
        )
        r.zadd(
            "rq:wip:default",
            {
                "abandoned": int(now) - 10,
                "expires-this-second": int(now),
                "running": int(now) + 90,
                "no-expiry": float("inf"),
            },
        )

        assert job_queue_size("default", redis_url=redis_url) == 5
        assert job_queue_size(redis_url=redis_url) == 5
        assert job_queue_size("default", redis_url=redis_url, skip_working=True) == 3


def test_job_queue_size_includes_scheduled_score_equal_to_now():
    frozen = datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC)
    with freeze_time(frozen):
        now = time.time()
        r = Redis.from_url(redis_url)
        r.zadd("rq:scheduled:default", {"edge-due": now})
        r.sadd("rq:queues", "rq:queue:default")

        assert job_queue_size("default", redis_url=redis_url) == 1
        assert job_queue_size(redis_url=redis_url) == 1


def test_job_queue_size_includes_fractional_second_due_score():
    frozen = datetime(2026, 8, 2, 12, 0, 0, 750_000, tzinfo=UTC)
    with freeze_time(frozen):
        now = time.time()
        assert now != int(now)
        fractional_due = int(now) + 0.5
        assert int(now) < fractional_due <= now

        r = Redis.from_url(redis_url)
        r.zadd("rq:scheduled:default", {"fractional-due": fractional_due})
        r.sadd("rq:queues", "rq:queue:default")

        assert job_queue_size("default", redis_url=redis_url) == 1
        assert job_queue_size(redis_url=redis_url) == 1


def test_job_queue_latency_scheduled_due_age_and_empty_edge():
    frozen = datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC)
    with freeze_time(frozen):
        now = time.time()
        r = Redis.from_url(redis_url)
        r.zadd("rq:scheduled:default", {"edge-due": now})
        r.sadd("rq:queues", "rq:queue:default")

        assert job_queue_latency("default", redis_url=redis_url) == 0

        r.zadd("rq:scheduled:default", {"late-due": now - 90})
        assert job_queue_latency("default", redis_url=redis_url) == pytest.approx(
            90, abs=0.01
        )
        assert job_queue_size("default", redis_url=redis_url) == 2


def test_job_queue_latency_excludes_wip_and_future_scheduled():
    r = Redis.from_url(redis_url)
    now = time.time()
    old_enqueued_at = datetime.fromtimestamp(now - 500, UTC).isoformat()

    r.hset("rq:job:working-job", "enqueued_at", old_enqueued_at)
    r.hset("rq:job:future-job", "enqueued_at", old_enqueued_at)
    r.zadd("rq:scheduled:default", {"future-job": now + 200})
    r.zadd("rq:wip:default", {"working-job": int(now) + 90})
    r.sadd("rq:queues", "rq:queue:default")

    assert job_queue_latency("default", redis_url=redis_url) == 0.0

    r.zadd("rq:scheduled:default", {"due-job": now - 40})

    assert job_queue_latency("default", redis_url=redis_url) == pytest.approx(40, abs=1)
    assert job_queue_latency(redis_url=redis_url) == pytest.approx(40, abs=1)


def test_job_queue_size_and_latency_mixed():
    r = Redis.from_url(redis_url)
    now = time.time()

    r.rpush("rq:queue:default", "live-a", "live-b")
    r.sadd("rq:queues", "rq:queue:default")
    r.zadd(
        "rq:scheduled:default",
        {
            "due-a": now - 30,
            "future-a": now + 60,
        },
    )
    r.zadd(
        "rq:wip:default",
        {"wip-a": int(now) + 90, "wip-b": int(now) + 30, "abandoned": int(now) - 5},
    )

    assert job_queue_size("default", redis_url=redis_url) == 5
    assert job_queue_size("default", redis_url=redis_url, skip_working=True) == 3
    assert job_queue_working("default", redis_url=redis_url) == 2
    assert job_queue_latency("default", redis_url=redis_url) == pytest.approx(30, abs=1)


def test_job_queue_working_idle_is_zero():
    working = job_queue_working(redis_url=redis_url)
    assert_integer_count(working)
    assert working == 0
    assert job_queue_working("default", redis_url=redis_url) == 0


def test_job_queue_working_counts_in_flight_and_filters_queues():
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90
    r.sadd("rq:queues", "rq:queue:default", "rq:queue:mailer", "rq:queue:critical")
    r.zadd("rq:wip:default", {"w1": expires_at})
    r.zadd("rq:wip:mailer", {"w2": expires_at, "w3": expires_at})
    r.rpush("rq:queue:default", "live-1")

    working = job_queue_working(redis_url=redis_url)
    assert_integer_count(working)
    assert working == 3
    assert job_queue_working("default", redis_url=redis_url) == 1
    assert job_queue_working("mailer", redis_url=redis_url) == 2
    assert job_queue_working("critical", redis_url=redis_url) == 0
    assert job_queue_working("default", "mailer", redis_url=redis_url) == 3
    assert job_queue_size("default", redis_url=redis_url, skip_working=True) == 1
    assert job_queue_size("mailer", redis_url=redis_url, skip_working=True) == 0


def test_job_queue_working_counts_unexpired_members_only():
    frozen = datetime(2026, 8, 2, 12, 0, 0, 750_000, tzinfo=UTC)
    with freeze_time(frozen):
        now = int(time.time())
        r = Redis.from_url(redis_url)
        r.zadd(
            "rq:wip:default",
            {
                "expired": now - 1,
                "expires-this-second": now,
                "inside-this-second": now + 0.5,
                "renewed": now + 90,
                "no-expiry": float("inf"),
            },
        )
        r.sadd("rq:queues", "rq:queue:default")

        assert job_queue_working("default", redis_url=redis_url) == 3
        assert job_queue_working(redis_url=redis_url) == 3


def test_job_queue_working_agrees_with_rq_on_abandoned_jobs():
    frozen = datetime(2026, 8, 2, 12, 0, 0, 750_000, tzinfo=UTC)
    with freeze_time(frozen):
        now = int(time.time())
        r = Redis.from_url(redis_url)
        r.zadd(
            "rq:wip:default",
            {"expired:1": now - 1, "boundary:1": now, "running:1": now + 1},
        )

        registry = StartedJobRegistry("default", connection=r)
        abandoned = {job_id.split(":")[0] for job_id in registry.get_expired_job_ids()}
        assert abandoned == {"expired", "boundary"}
        assert job_queue_working("default", redis_url=redis_url) == 1


_seen_while_running: dict[str, int] = {}


def _sample_while_running():
    _seen_while_running["working"] = job_queue_working("default", redis_url=redis_url)
    _seen_while_running["size"] = job_queue_size("default", redis_url=redis_url)
    _seen_while_running["waiting"] = job_queue_size(
        "default", redis_url=redis_url, skip_working=True
    )


def test_size_and_working_count_the_job_a_worker_runs(monkeypatch):
    monkeypatch.setattr(SimpleWorker, "subscribe", lambda self: None)
    connection = Redis.from_url(redis_url)
    queue = Queue("default", connection=connection)
    queue.enqueue(_sample_while_running)
    _seen_while_running.clear()
    assert job_queue_size("default", redis_url=redis_url) == 1

    SimpleWorker([queue], connection=connection).work(
        burst=True, logging_level="WARNING"
    )

    assert _seen_while_running == {"working": 1, "size": 1, "waiting": 0}
    assert job_queue_working("default", redis_url=redis_url) == 0
    assert job_queue_size("default", redis_url=redis_url) == 0


@pytest.mark.asyncio
async def test_async_job_queue_working():
    r = Redis.from_url(redis_url)
    r.sadd("rq:queues", "rq:queue:default")
    r.zadd("rq:wip:default", {"w1": int(time.time()) + 90})
    assert await async_job_queue_working(redis_url=redis_url) == 1
    assert await async_job_queue_working("default", redis_url=redis_url) == 1
    assert await async_job_queue_working("critical", redis_url=redis_url) == 0


def test_plan_execute_rq_jqs_counts_running_jobs_and_samples_no_wrk(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", redis_url)
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90
    r.sadd("rq:queues", "rq:queue:default")
    r.rpush("rq:queue:default", "live-1")
    r.zadd("rq:wip:default", {"w1": expires_at, "w2": expires_at})

    sample_plan(
        {
            "name": "worker",
            "adapter": "rq",
            "strategy": "jqs",
            "queues": ["default"],
            "options": {},
        }
    )

    flushed = HireFire.configuration.buffer.flush()
    assert "worker" in flushed
    assert "jqs" in flushed["worker"]
    assert "wrk" not in flushed["worker"]
    jqs_value = list(flushed["worker"]["jqs"].values())[-1]
    assert jqs_value == job_queue_size("default", redis_url=redis_url)
    assert job_queue_working("default", redis_url=redis_url) == 2
    assert jqs_value == 3


def test_plan_execute_rq_jqs_skip_working_still_samples_wrk(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", redis_url)
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90
    r.sadd("rq:queues", "rq:queue:default")
    r.rpush("rq:queue:default", "live-1")
    r.zadd("rq:wip:default", {"w1": expires_at, "w2": expires_at})

    sample_plan(
        {
            "name": "worker",
            "adapter": "rq",
            "strategy": "jqs",
            "queues": ["default"],
            "options": {"skip_working": True},
        }
    )

    flushed = HireFire.configuration.buffer.flush()
    assert list(flushed["worker"]["jqs"].values())[-1] == 1
    assert list(flushed["worker"]["wrk"].values())[-1] == 2


def test_plan_execute_rq_jql_also_samples_wrk(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", redis_url)
    r = Redis.from_url(redis_url)
    r.sadd("rq:queues", "rq:queue:default")
    r.zadd("rq:wip:default", {"w1": int(time.time()) + 90})

    sample_plan(
        {
            "name": "worker",
            "adapter": "rq",
            "strategy": "jql",
            "queues": ["default"],
            "options": {},
        }
    )

    flushed = HireFire.configuration.buffer.flush()
    assert "jql" in flushed["worker"]
    assert list(flushed["worker"]["wrk"].values())[-1] == 1


def test_plan_execute_rq_empty_queues_samples_all_wrk(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", redis_url)
    r = Redis.from_url(redis_url)
    expires_at = int(time.time()) + 90
    r.sadd("rq:queues", "rq:queue:default", "rq:queue:mailer")
    r.zadd("rq:wip:default", {"w1": expires_at})
    r.zadd("rq:wip:mailer", {"w2": expires_at})

    sample_plan(
        {
            "name": "worker",
            "adapter": "rq",
            "strategy": "jqs",
            "queues": [],
            "options": {"skip_working": True},
        }
    )

    flushed = HireFire.configuration.buffer.flush()
    wrk_value = list(flushed["worker"]["wrk"].values())[-1]
    assert wrk_value == 2
    assert wrk_value == job_queue_working(redis_url=redis_url)


def _clear_redis_env(monkeypatch):
    for key in (
        "HIREFIRE_RQ_URL",
        "REDIS_TLS_URL",
        "REDIS_URL",
        "REDISTOGO_URL",
        "REDISCLOUD_URL",
        "OPENREDIS_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_resolve_redis_url_multi_key_precedence(monkeypatch):
    _clear_redis_env(monkeypatch)
    monkeypatch.setenv("OPENREDIS_URL", "redis://openredis/0")
    monkeypatch.setenv("REDISCLOUD_URL", "redis://rediscloud/0")
    monkeypatch.setenv("REDISTOGO_URL", "redis://redistogo/0")
    monkeypatch.setenv("REDIS_URL", "redis://redis-url/0")
    monkeypatch.setenv("REDIS_TLS_URL", "rediss://redis-tls/0")
    monkeypatch.setenv("HIREFIRE_RQ_URL", "redis://hirefire/0")
    assert _resolve_redis_url(None) == "rediss://redis-tls/0"

    monkeypatch.delenv("REDIS_TLS_URL")
    assert _resolve_redis_url(None) == "redis://redis-url/0"

    monkeypatch.delenv("REDIS_URL")
    assert _resolve_redis_url(None) == "redis://redistogo/0"

    monkeypatch.delenv("REDISTOGO_URL")
    assert _resolve_redis_url(None) == "redis://rediscloud/0"

    monkeypatch.delenv("REDISCLOUD_URL")
    assert _resolve_redis_url(None) == "redis://openredis/0"


def test_a_blank_variable_of_the_redis_ladder_is_absent(monkeypatch):
    _clear_redis_env(monkeypatch)
    monkeypatch.setenv("REDIS_TLS_URL", "  ")
    monkeypatch.setenv("REDIS_URL", " redis://redis-url/0 ")

    assert _resolve_redis_url(None) == "redis://redis-url/0"

    monkeypatch.setenv("REDIS_URL", "")

    assert _resolve_redis_url(None) == "redis://localhost:6379/0"


@pytest.fixture
def queues_in_the_order_given(monkeypatch):
    monkeypatch.setattr(
        macro, "normalize_queues", lambda *queues, allow_empty: list(queues)
    )


@pytest.mark.parametrize("queues", [("bad", "good"), ("good", "bad")])
def test_job_queue_latency_skips_non_utf8_live_id(queues, queues_in_the_order_given):
    r = Redis.from_url(redis_url)
    r.sadd("rq:queues", "rq:queue:good", "rq:queue:bad")
    r.rpush("rq:queue:good", "jobgood")
    r.hset("rq:job:jobgood", "enqueued_at", "2020-01-01T00:00:00.000000Z")
    r.rpush("rq:queue:bad", b"\xff\xfe")

    latency = job_queue_latency(*queues, redis_url=redis_url)
    assert latency > 0
    assert job_queue_size(*queues, redis_url=redis_url) == 2
    assert job_queue_working(*queues, redis_url=redis_url) == 0


@pytest.mark.parametrize("queues", [("bad", "good"), ("good", "bad")])
def test_job_queue_latency_skips_corrupt_enqueued_at(queues, queues_in_the_order_given):
    r = Redis.from_url(redis_url)
    r.sadd("rq:queues", "rq:queue:good", "rq:queue:bad")
    r.rpush("rq:queue:good", "jobgood")
    r.hset("rq:job:jobgood", "enqueued_at", "2020-01-01T00:00:00.000000Z")
    r.rpush("rq:queue:bad", "jobbad")
    r.hset("rq:job:jobbad", "enqueued_at", "not-a-timestamp")

    latency = job_queue_latency(*queues, redis_url=redis_url)
    assert latency > 0
    assert job_queue_size(*queues, redis_url=redis_url) == 2
    assert job_queue_working(*queues, redis_url=redis_url) == 0


def test_a_member_of_the_registered_queues_without_the_queue_prefix_is_ignored():
    r = Redis.from_url(redis_url)
    r.sadd("rq:queues", "rq:queue:default", "stray")
    r.rpush("rq:queue:default", "one")
    r.rpush("rq:queue:stray", "two")
    r.rpush("stray", "three")

    assert job_queue_size(redis_url=redis_url) == 1


def test_sample_redis_sets_socket_timeouts(monkeypatch):
    seen: dict[str, object] = {}
    real_from_url = Redis.from_url

    def tracking_from_url(url, **kwargs):
        seen.update(kwargs)
        return real_from_url(url, **kwargs)

    monkeypatch.setattr(macro.redis.Redis, "from_url", tracking_from_url)
    assert job_queue_size("default", redis_url=redis_url) == 0
    assert seen["socket_timeout"] == 5.0
    assert seen["socket_connect_timeout"] == 5.0


def test_hirefire_rq_url_is_plan_only(monkeypatch):
    _clear_redis_env(monkeypatch)
    monkeypatch.setenv("HIREFIRE_RQ_URL", "redis://hf/1")
    monkeypatch.setenv("REDIS_URL", "redis://local/0")
    assert _resolve_redis_url(None) == "redis://local/0"
    assert macro.plan_connection_options() == {"redis_url": "redis://hf/1"}


def _ping(url):
    client = _open_redis(url)
    try:
        return client.ping()
    finally:
        client.close()


def test_on_heroku_a_rediss_url_is_read_without_verifying_its_certificate(
    tls_redis, monkeypatch
):
    monkeypatch.setenv("DYNO", "worker.1")

    assert _ping(tls_redis.url) is True


def test_off_heroku_the_certificate_of_a_rediss_url_is_verified(tls_redis):
    with pytest.raises(RedisConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
        _ping(tls_redis.url)


def test_on_heroku_a_rediss_url_that_sets_ssl_cert_reqs_is_followed(
    tls_redis, monkeypatch
):
    monkeypatch.setenv("DYNO", "worker.1")

    with pytest.raises(RedisConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
        _ping(tls_redis.url + "?ssl_cert_reqs=required")


def test_every_name_that_the_macro_declares_public_exists():
    assert missing_public_names(macro) == []


def test_job_queue_working_default_redis_url(monkeypatch):
    monkeypatch.setenv("REDIS_URL", redis_url)
    assert job_queue_working("test_default_redis_url") == 0


def test_job_queue_latency_reads_the_scheduled_jobs_of_every_queue(
    queues_in_the_order_given,
):
    r = Redis.from_url(redis_url)
    r.zadd("rq:scheduled:second", {"due-job": time.time() - 40})

    latency = job_queue_latency("first", "second", "third", redis_url=redis_url)

    assert latency == pytest.approx(40, abs=1)


@pytest.mark.parametrize(
    "sample", [job_queue_size, job_queue_latency, job_queue_working]
)
def test_a_sample_closes_its_connection_before_it_returns(sample, monkeypatch):
    from_url = Redis.from_url
    kept = []

    def keep(url, **options):
        kept.append(from_url(url, **options))
        return kept[-1]

    observer = from_url(redis_url)
    before = {client["id"] for client in observer.client_list()}
    monkeypatch.setattr(macro.redis.Redis, "from_url", keep)

    sample("default", redis_url=redis_url)

    wait_until(
        lambda: not ({client["id"] for client in observer.client_list()} - before),
    )
    assert len(kept) == 1


RQ_MAJOR = int(rq.__version__.split(".")[0])

_JOB_THAT_SAMPLES = """
from hirefire_resource.macro import rq as macro

url = None
seen = {}


def sample():
    seen["working"] = macro.job_queue_working("default", redis_url=url)
    seen["all_working"] = macro.job_queue_working(redis_url=url)
"""

_SAMPLE_UNDER_A_KEY_PREFIX = """
import json
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, sys.argv[2])

from redis import Redis
from rq import Queue, SimpleWorker

import job_that_samples
from hirefire_resource.macro import rq as macro

url = sys.argv[1]
job_that_samples.url = url
connection = Redis.from_url(url)
queue = Queue("default", connection=connection)
queue.enqueue(job_that_samples.sample)
queue.enqueue_at(datetime.fromtimestamp(time.time() - 30, timezone.utc), "os.getpid")
before = {
    "size": macro.job_queue_size("default", redis_url=url),
    "all_size": macro.job_queue_size(redis_url=url),
    "latency": macro.job_queue_latency("default", redis_url=url),
    "all_latency": macro.job_queue_latency(redis_url=url),
}
keys = sorted(key.decode() for key in connection.keys("*"))
SimpleWorker.subscribe = lambda self: None
SimpleWorker([queue], connection=connection).work(burst=True, logging_level="WARNING")
print(json.dumps({"before": before, "seen": job_that_samples.seen, "keys": keys}))
"""


@pytest.mark.parametrize("prefix", ["app", "{rq}"])
def test_a_queue_is_sampled_under_the_key_prefix_that_rq_writes(prefix, tmp_path):
    (tmp_path / "job_that_samples.py").write_text(_JOB_THAT_SAMPLES)
    result = subprocess.run(
        [sys.executable, "-c", _SAMPLE_UNDER_A_KEY_PREFIX, redis_url, str(tmp_path)],
        env={**os.environ, "RQ_KEY_PREFIX": prefix},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    sampled = json.loads(result.stdout.splitlines()[-1])
    written = prefix if RQ_MAJOR >= 3 else "rq"

    assert sampled["keys"]
    assert all(key.startswith(f"{written}:") for key in sampled["keys"])
    before = sampled["before"]
    assert (before["size"], before["all_size"]) == (2, 2)
    assert 30 <= before["latency"] < 35
    assert 30 <= before["all_latency"] < 35
    assert sampled["seen"] == {"working": 1, "all_working": 1}


def _jobs_under(prefix, count):
    r = Redis.from_url(redis_url)
    r.rpush(f"{prefix}:queue:default", *[f"{prefix}-job-{n}" for n in range(count)])
    r.sadd(f"{prefix}:queues", f"{prefix}:queue:default")


def _jobs_under_three_prefixes():
    _jobs_under("rq", 1)
    _jobs_under("app", 2)
    _jobs_under("other", 3)


def test_with_rq_imported_the_key_prefix_is_the_one_rq_resolved(monkeypatch):
    monkeypatch.setattr(
        sys.modules["rq.defaults"], "RQ_KEY_PREFIX", "app", raising=False
    )
    monkeypatch.setenv("RQ_KEY_PREFIX", "other")
    _jobs_under_three_prefixes()

    assert job_queue_size("default", redis_url=redis_url) == 2
    assert job_queue_size(redis_url=redis_url) == 2


def test_with_an_rq_imported_that_has_no_key_prefix_the_keys_are_under_rq(
    monkeypatch,
):
    monkeypatch.delattr(sys.modules["rq.defaults"], "RQ_KEY_PREFIX", raising=False)
    monkeypatch.setenv("RQ_KEY_PREFIX", "app")
    _jobs_under_three_prefixes()

    assert job_queue_size("default", redis_url=redis_url) == 1
    assert job_queue_size(redis_url=redis_url) == 1


def test_without_rq_imported_the_key_prefix_comes_from_the_environment(monkeypatch):
    monkeypatch.delitem(sys.modules, "rq.defaults")
    monkeypatch.setattr(macro, "_INSTALLED_RQ_READS_KEY_PREFIX", True)
    monkeypatch.setenv("RQ_KEY_PREFIX", "app")
    _jobs_under_three_prefixes()
    Redis.from_url(redis_url).sadd("app:queues", "other:queue:default")

    assert job_queue_size("default", redis_url=redis_url) == 2
    assert job_queue_size(redis_url=redis_url) == 2


@pytest.mark.parametrize("environment", [None, " "])
def test_without_rq_imported_or_a_key_prefix_in_the_environment_the_keys_are_under_rq(
    monkeypatch, environment
):
    monkeypatch.delitem(sys.modules, "rq.defaults")
    monkeypatch.setattr(macro, "_INSTALLED_RQ_READS_KEY_PREFIX", True)
    if environment is None:
        monkeypatch.delenv("RQ_KEY_PREFIX", raising=False)
    else:
        monkeypatch.setenv("RQ_KEY_PREFIX", environment)
    _jobs_under_three_prefixes()

    assert job_queue_size("default", redis_url=redis_url) == 1


def test_without_rq_imported_an_installed_rq_older_than_3_keeps_its_keys_under_rq(
    monkeypatch,
):
    monkeypatch.delitem(sys.modules, "rq.defaults")
    monkeypatch.setattr(macro, "_INSTALLED_RQ_READS_KEY_PREFIX", False)
    monkeypatch.setenv("RQ_KEY_PREFIX", "app")
    _jobs_under_three_prefixes()

    assert job_queue_size("default", redis_url=redis_url) == 1


def test_the_installed_rq_reads_the_key_prefix_from_version_3_on():
    assert macro._installed_rq_reads_key_prefix() is (RQ_MAJOR >= 3)
    assert macro._INSTALLED_RQ_READS_KEY_PREFIX is (RQ_MAJOR >= 3)


@pytest.mark.parametrize(
    ("installed", "reads"),
    [
        ("0.13.0", False),
        ("1.16.2", False),
        ("2.12.0", False),
        ("3.0.0", True),
        ("3.0.1", True),
        ("10.0.0", True),
    ],
)
def test_an_installed_rq_reads_the_key_prefix_by_its_version(
    monkeypatch, installed, reads
):
    monkeypatch.setattr(macro, "version", lambda name: {"rq": installed}[name])

    assert macro._installed_rq_reads_key_prefix() is reads


def test_without_an_installed_rq_the_environment_decides(monkeypatch):
    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(macro, "version", missing)

    assert macro._installed_rq_reads_key_prefix() is True


@pytest.mark.filterwarnings(
    "ignore:This process .* is multi-threaded:DeprecationWarning"
)
def test_a_job_that_rq_forks_for_in_a_web_process_leaves_its_dispatcher_running(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.setenv("HIREFIRE_DATA_URL", "http://127.0.0.1:9")
    HireFire.boot()
    dispatcher = HireFire.configuration.dispatcher
    session = dispatcher._session
    connection = Redis.from_url(redis_url)
    queue = Queue("default", connection=connection)
    job = queue.enqueue("os.getpid")

    Worker([queue], connection=connection).work(burst=True, logging_level="WARNING")

    assert job.get_status(refresh=True) == "finished"
    assert dispatcher.running()
    assert dispatcher._session is session


def test_empty_registered_queues_execute_no_redis_pipelines(monkeypatch):
    pipelines = []

    class FakeClient:
        def smembers(self, _key):
            return set()

        def pipeline(self):
            pipelines.append(1)
            raise AssertionError("pipeline must not be created when no queues exist")

        def close(self):
            pass

    monkeypatch.setattr(macro, "_open_redis", lambda _url: FakeClient())

    assert job_queue_size() == 0
    assert job_queue_latency() == 0.0
    assert job_queue_working() == 0
    assert pipelines == []


def test_idle_job_queue_latency_executes_one_pipeline(monkeypatch):
    executes = []

    class FakePipeline:
        def lindex(self, _key, _index):
            pass

        def zrangebyscore(self, _key, _min, _max, **_kwargs):
            pass

        def hget(self, _key, _field):
            raise AssertionError("second pipeline must not run when no live jobs exist")

        def execute(self):
            executes.append(1)
            return [None, []]

    class FakeClient:
        def pipeline(self):
            return FakePipeline()

        def close(self):
            pass

    monkeypatch.setattr(macro, "_open_redis", lambda _url: FakeClient())

    assert job_queue_latency("default") == 0.0
    assert executes == [1]


def test_resolve_redis_url_treats_blank_explicit_url_as_unset_and_strips_whitespace(
    monkeypatch,
):
    _clear_redis_env(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://from-env/0")

    assert _resolve_redis_url("   ") == "redis://from-env/0"
    assert _resolve_redis_url("  redis://explicit/1  ") == "redis://explicit/1"


def test_plan_connection_options_empty_without_env():
    assert macro.plan_connection_options() == {}


def test_plan_connection_options_ignore_blank(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", "   ")
    assert macro.plan_connection_options() == {}


def test_plan_options_allowlist_skip_working_for_jqs():
    options = macro.plan_options(
        "jqs", {"skip_working": True, "redis_url": "redis://other/0"}
    )

    assert options == {"skip_working": True}


def test_plan_options_keep_a_false_skip_working():
    assert macro.plan_options("jqs", {"skip_working": False}) == {"skip_working": False}


def test_plan_options_drop_a_non_boolean_skip_working():
    assert macro.plan_options("jqs", {"skip_working": "true"}) == {}
    assert macro.plan_options("jqs", {"skip_working": 1}) == {}
    assert macro.plan_options("jqs", {"skip_working": None}) == {}
    assert macro.plan_options("jqs", None) == {}


def test_plan_options_jql_never_receives_skip_working():
    assert macro.plan_options("jql", {"skip_working": True}) == {}


def test_sample_wave_hooks_default_to_noops():
    assert macro.before_sample_job_queues is hooks.before_sample_job_queues
    assert macro.after_sample_job_queues is hooks.after_sample_job_queues
    assert macro.reinit_after_fork is hooks.reinit_after_fork
    assert macro.before_sample_job_queues() is None
    assert macro.after_sample_job_queues("token") is None
    assert macro.reinit_after_fork() is None


def test_plan_source_is_the_url_a_plan_sample_reads_without_its_credentials(
    monkeypatch,
):
    monkeypatch.setenv("REDIS_URL", "redis://user:secret@env-host:6379/2")

    assert macro.plan_source() == "redis://***@env-host:6379/2"
    assert macro.plan_source(redis_url="redis://hf/1") == "redis://hf/1"
    assert macro.plan_source(redis_url="redis://hf/1?password=secret") == (
        "redis://hf/1"
    )


def test_rq_worker_cli_config_starts_dispatcher(tmp_path):
    (tmp_path / "settings.py").write_text(
        "import os\n"
        "from hirefire_resource import HireFire\n"
        "from rq import Worker\n"
        "REDIS_URL = os.environ['REDIS_URL']\n"
        "Worker.subscribe = lambda self: None\n"
        "HireFire.boot()\n"
        "print(f'RUNNING={HireFire.configuration.dispatcher.running()}', flush=True)\n"
    )
    rq_bin = os.path.join(os.path.dirname(sys.executable), "rq")
    result = subprocess.run(
        [rq_bin, "worker", "-c", "settings", "--burst", "default"],
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "REDIS_URL": redis_url,
            "HIREFIRE_TOKEN": HIREFIRE_TOKEN,
            "HIREFIRE_DATA_URL": "http://127.0.0.1:9",
            "DYNO": "worker.1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "RUNNING=True" in result.stdout.splitlines()


@pytest.mark.parametrize(
    ("url", "leaked", "expected"),
    [
        ("redis://:pa/ss@host", ("pa", "ss"), "Invalid Redis URL: redis://***@host"),
        (
            "redis://:secret@host:notport/0",
            ("secret",),
            "Invalid Redis URL: redis://***@host:notport/0",
        ),
        (
            "default:secret@host:6379",
            ("secret",),
            "Invalid Redis URL: ***@host:6379",
        ),
    ],
)
def test_open_redis_does_not_leak_credentials_on_invalid_url(url, leaked, expected):
    with pytest.raises(ValueError) as failure:
        _open_redis(url)
    assert str(failure.value) == expected
    assert failure.value.__cause__ is None
    assert failure.value.__suppress_context__ is True
    for part in leaked:
        assert part not in str(failure.value)
