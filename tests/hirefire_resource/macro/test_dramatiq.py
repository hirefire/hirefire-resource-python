import importlib
import json
import logging
import os
import sys
import threading
import time
import uuid
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, patch

import dramatiq
import pika
import pytest
import redis
from dramatiq import Message
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.brokers.redis import RedisBroker
from dramatiq.brokers.stub import StubBroker
from pika.adapters.utils.connection_workflow import AMQPConnectorStackTimeout
from pika.exceptions import AMQPConnectionError

from hirefire_resource import HireFire, plan
from hirefire_resource.errors import MissingQueueError
from hirefire_resource.macro import dramatiq as dramatiq_macro
from hirefire_resource.macro.dramatiq import (
    _SAMPLE_AMQP_TIMEOUT,
    async_job_queue_latency,
    async_job_queue_size,
    job_queue_latency,
    job_queue_size,
)
from hirefire_resource.plan import hooks
from tests.helpers import (
    assert_float_seconds,
    assert_integer_count,
    assert_sample_bounded,
    blackhole_server,
    missing_public_names,
    sample_plan,
    wait_until,
)

redis_url = f"redis://127.0.0.1:{os.environ.get('REDIS_PORT', '6379')}/0"
amqp_url = f"amqp://guest:guest@127.0.0.1:{os.environ.get('RABBITMQ_PORT', '5672')}"
NAMESPACE = "dramatiq"

_ENV_LADDER_KEYS = (
    "AMQP_URL",
    "RABBITMQ_URL",
    "RABBITMQ_BIGWIG_URL",
    "CLOUDAMQP_URL",
    "REDIS_TLS_URL",
    "REDIS_URL",
    "REDISTOGO_URL",
    "REDISCLOUD_URL",
    "OPENREDIS_URL",
)


def _clear_broker_env(monkeypatch):
    for key in _ENV_LADDER_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("HIREFIRE_DRAMATIQ_URL", raising=False)
    monkeypatch.delenv("HIREFIRE_DRAMATIQ_NAMESPACE", raising=False)


@pytest.fixture(autouse=True)
def clear_redis():
    client = redis.Redis.from_url(redis_url)
    try:
        client.flushdb()
    finally:
        client.close()


def _encode(
    *,
    queue: str = "default",
    actor: str = "do_work",
    args: tuple = (),
    options: dict | None = None,
    message_timestamp: int | None = None,
) -> bytes:
    ts = message_timestamp if message_timestamp is not None else int(time.time() * 1000)
    msg = Message(
        queue_name=queue,
        actor_name=actor,
        args=args,
        kwargs={},
        options=options or {},
        message_id=str(uuid.uuid4()),
        message_timestamp=ts,
    )
    return msg.encode()


def _seed_live(
    client: redis.Redis,
    queue: str,
    *,
    age_s: float = 0,
    namespace: str = NAMESPACE,
    count: int = 1,
) -> None:
    now_ms = int(time.time() * 1000)
    ts = now_ms - int(age_s * 1000)
    for i in range(count):
        mid = str(uuid.uuid4())
        body = _encode(
            queue=queue,
            args=(i,),
            options={"redis_message_id": mid},
            message_timestamp=ts,
        )
        client.rpush(f"{namespace}:{queue}", mid)
        client.hset(f"{namespace}:{queue}.msgs", mid, body)


def _seed_delayed(
    client: redis.Redis,
    queue: str,
    *,
    eta_offset_s: float,
    age_s: float = 0,
    namespace: str = NAMESPACE,
) -> str:
    now_ms = int(time.time() * 1000)
    mid = str(uuid.uuid4())
    eta = now_ms + int(eta_offset_s * 1000)
    ts = now_ms - int(age_s * 1000)
    body = _encode(
        queue=queue,
        options={"redis_message_id": mid, "eta": eta},
        message_timestamp=ts,
    )
    client.rpush(f"{namespace}:{queue}.DQ", mid)
    client.hset(f"{namespace}:{queue}.DQ.msgs", mid, body)
    return mid


def _seed_working(
    client: redis.Redis,
    queue: str,
    *,
    age_s: float = 120,
    namespace: str = NAMESPACE,
) -> None:
    mid = str(uuid.uuid4())
    ts = int(time.time() * 1000) - int(age_s * 1000)
    body = _encode(
        queue=queue,
        options={"redis_message_id": mid},
        message_timestamp=ts,
    )
    client.hset(f"{namespace}:{queue}.msgs", mid, body)
    client.sadd(f"{namespace}:__acks__.worker-1.{queue}", mid)


def _seed_xq(
    client: redis.Redis,
    queue: str,
    *,
    age_s: float = 120,
    namespace: str = NAMESPACE,
) -> None:
    mid = str(uuid.uuid4())
    ts = int(time.time() * 1000) - int(age_s * 1000)
    body = _encode(
        queue=queue,
        options={"redis_message_id": mid},
        message_timestamp=ts,
    )
    client.zadd(f"{namespace}:{queue}.XQ", {mid: ts})
    client.hset(f"{namespace}:{queue}.XQ.msgs", mid, body)


def test_library_loaded_is_true_when_dramatiq_package_is_imported():
    assert plan.load_macro("dramatiq") is not None
    assert plan.any_library_loaded()


def test_job_queue_size_requires_queues():
    with pytest.raises(MissingQueueError):
        job_queue_size(broker_url=redis_url)


@pytest.mark.parametrize("queues", [(".DQ",), (".XQ",), (".DQ", ".XQ"), (" .DQ ",)])
def test_suffix_only_queue_names_raise_missing_queue_error(queues):
    with pytest.raises(MissingQueueError):
        job_queue_size(*queues, broker_url=redis_url)
    with pytest.raises(MissingQueueError):
        job_queue_latency(*queues, broker_url=redis_url)


def test_suffix_only_queue_name_alongside_valid_queue_is_skipped():
    assert dramatiq_macro._canonical_queues(".DQ", ".XQ", "default") == {"default"}


def test_job_queue_size_empty_queue():
    size = job_queue_size("default", broker_url=redis_url)
    assert_integer_count(size)
    assert size == 0


def test_job_queue_size_live_only():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2)
        _seed_live(client, "mailer", count=1)
        size = job_queue_size("default", broker_url=redis_url)
        assert_integer_count(size)
        assert size == 2
        assert job_queue_size("mailer", broker_url=redis_url) == 1
        assert job_queue_size("default", "mailer", broker_url=redis_url) == 3
    finally:
        client.close()


def test_job_queue_size_due_delayed_counted_future_excluded():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2)
        _seed_delayed(client, "default", eta_offset_s=-30)
        _seed_delayed(client, "default", eta_offset_s=60)
        assert client.llen(f"{NAMESPACE}:default") == 2
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert job_queue_size("default", broker_url=redis_url) == 3
        assert client.llen(f"{NAMESPACE}:default") == 2
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
    finally:
        client.close()


def test_job_queue_size_due_only():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=-20)
        _seed_delayed(client, "default", eta_offset_s=-5)
        assert client.llen(f"{NAMESPACE}:default") == 0
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert job_queue_size("default", broker_url=redis_url) == 2
    finally:
        client.close()


def test_job_queue_size_future_only_excluded():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=120)
        _seed_delayed(client, "default", eta_offset_s=300)
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert job_queue_size("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_size_working_and_xq_excluded():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_working(client, "default")
        _seed_xq(client, "default")
        assert client.llen(f"{NAMESPACE}:default") == 0
        assert client.scard(f"{NAMESPACE}:__acks__.worker-1.default") == 1
        assert client.zcard(f"{NAMESPACE}:default.XQ") == 1
        assert job_queue_size("default", broker_url=redis_url) == 0
        _seed_live(client, "default", count=1)
        assert client.llen(f"{NAMESPACE}:default") == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
    finally:
        client.close()


def test_job_queue_size_namespace():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2, namespace="app")
        assert job_queue_size("default", broker_url=redis_url, namespace="app") == 2
        assert job_queue_size("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_size_dedupes_and_canonicalizes_dq_suffix():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2)
        _seed_delayed(client, "default", eta_offset_s=60)
        assert job_queue_size("default.DQ", broker_url=redis_url) == 2
        assert (
            job_queue_size(
                "default", " default ", "default", "default.DQ", broker_url=redis_url
            )
            == 2
        )
    finally:
        client.close()


def test_job_queue_size_decode_responses_url():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=1)
        decode_url = (
            redis_url + ("&" if "?" in redis_url else "?") + "decode_responses=true"
        )
        assert job_queue_size("default", broker_url=decode_url) == 1
    finally:
        client.close()


def test_job_queue_size_real_redis_broker_enqueue():
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    try:
        broker.declare_queue("default")
        msg = Message(
            queue_name="default",
            actor_name="do_work",
            args=(1,),
            kwargs={},
            options={},
        )
        broker.enqueue(msg)
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_size("default", broker=broker) == 1
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_size_broker_xor_broker_url():
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    try:
        with pytest.raises(ValueError, match="both 'broker' and 'broker_url'"):
            job_queue_size("default", broker=broker, broker_url=redis_url)
    finally:
        broker.close()


def test_job_queue_size_broker_injection_does_not_close_client(monkeypatch):
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    closes = []
    try:
        broker.declare_queue("default")
        broker.enqueue(
            Message(
                queue_name="default",
                actor_name="do_work",
                args=(),
                kwargs={},
                options={},
            )
        )
        monkeypatch.setattr(broker.client, "close", lambda: closes.append("close"))
        assert job_queue_size("default", broker=broker) == 1
        assert job_queue_latency("default", broker=broker) >= 0.0
        assert closes == []
        assert broker.client.llen(f"{NAMESPACE}:default") == 1
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_size_url_owned_client_closed(monkeypatch):
    closed = {"n": 0}
    real_from_url = redis.Redis.from_url

    def tracking_from_url(url, **kwargs):
        client = real_from_url(url, **kwargs)
        original_close = client.close

        def close():
            closed["n"] += 1
            return original_close()

        monkeypatch.setattr(client, "close", close)
        return client

    monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
    assert job_queue_size("default", broker_url=redis_url) == 0
    assert closed["n"] == 1


def test_a_redis_client_that_fails_to_close_does_not_fail_the_sample(monkeypatch):
    real_from_url = redis.Redis.from_url
    opened = []

    def from_url(url, **kwargs):
        client = real_from_url(url, **kwargs)
        opened.append(client.close)
        client.close = MagicMock(side_effect=redis.exceptions.RedisError("gone"))
        return client

    monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", from_url)
    try:
        assert job_queue_size("default", broker_url=redis_url) == 0
    finally:
        for close in opened:
            close()


def test_an_id_on_the_queue_whose_message_is_gone_has_no_latency_and_no_due_count():
    client = redis.Redis.from_url(redis_url)
    try:
        client.rpush(f"{NAMESPACE}:default", "gone")
        client.rpush(f"{NAMESPACE}:default.DQ", "gone")

        assert job_queue_latency("default", broker_url=redis_url) == 0.0
        assert job_queue_size("default", broker_url=redis_url) == 1
    finally:
        client.close()


def test_latency_reads_the_first_timestamp_of_a_message_that_only_parses_as_json(
    monkeypatch,
):
    client = redis.Redis.from_url(redis_url)
    try:
        monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: 1_722_600_000_000)
        client.rpush(f"{NAMESPACE}:default", "one")
        client.hset(
            f"{NAMESPACE}:default.msgs",
            "one",
            '{"message_timestamp": 1722599980000}',
        )

        assert job_queue_latency("default", broker_url=redis_url) == 20.0
    finally:
        client.close()


def test_job_queue_latency_empty():
    latency = job_queue_latency("default", broker_url=redis_url)
    assert_float_seconds(latency)
    assert latency == 0


def test_job_queue_latency_live_head_age():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", age_s=200)
        _seed_live(client, "mailer", age_s=50)
        latency = job_queue_latency("default", broker_url=redis_url)
        assert_float_seconds(latency)
        assert latency == pytest.approx(200, abs=5)
        assert job_queue_latency("mailer", broker_url=redis_url) == pytest.approx(
            50, abs=5
        )
        assert job_queue_latency(
            "default", "mailer", broker_url=redis_url
        ) == pytest.approx(200, abs=5)
    finally:
        client.close()


def test_job_queue_latency_uses_lindex_zero_not_max_ready_age():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", age_s=25, count=1)
        _seed_live(client, "default", age_s=400, count=1)
        assert client.llen(f"{NAMESPACE}:default") == 2
        head_id = client.lindex(f"{NAMESPACE}:default", 0)
        tail_id = client.lindex(f"{NAMESPACE}:default", -1)
        assert head_id != tail_id
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            25, abs=5
        )
        tail_body = client.hget(f"{NAMESPACE}:default.msgs", tail_id)
        tail_msg = Message.decode(tail_body)
        now_ms = int(time.time() * 1000)
        tail_age = (now_ms - int(tail_msg.message_timestamp)) / 1000.0
        assert tail_age == pytest.approx(400, abs=5)
    finally:
        client.close()


def test_job_queue_latency_due_delayed_lateness():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=-150)
        _seed_delayed(client, "default", eta_offset_s=-450)
        _seed_delayed(client, "default", eta_offset_s=120)
        assert client.llen(f"{NAMESPACE}:default.DQ") == 3
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            450, abs=5
        )
    finally:
        client.close()


def test_job_queue_latency_future_only_is_zero():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=90)
        _seed_delayed(client, "default", eta_offset_s=300)
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_latency_max_of_live_and_due():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", age_s=80)
        _seed_delayed(client, "default", eta_offset_s=-300)
        assert client.llen(f"{NAMESPACE}:default") == 1
        assert client.llen(f"{NAMESPACE}:default.DQ") == 1
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            300, abs=5
        )
        client.flushdb()
        _seed_live(client, "default", age_s=500)
        _seed_delayed(client, "default", eta_offset_s=-40)
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            500, abs=5
        )
    finally:
        client.close()


def test_job_queue_latency_working_and_xq_excluded():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_working(client, "default")
        _seed_xq(client, "default")
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_latency_corrupt_head_does_not_hide_sibling():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", age_s=180)
        mid = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:broken", mid)
        client.hset(f"{NAMESPACE}:broken.msgs", mid, b"not-json-{{{")
        assert job_queue_latency(
            "default", "broken", broker_url=redis_url
        ) == pytest.approx(180, abs=5)
        assert job_queue_size("default", "broken", broker_url=redis_url) == 2
    finally:
        client.close()


def test_job_queue_latency_corrupt_live_head_is_zero_size_still_counts():
    client = redis.Redis.from_url(redis_url)
    try:
        mid = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default", mid)
        client.hset(f"{NAMESPACE}:default.msgs", mid, b"not-json-{{{")
        assert client.llen(f"{NAMESPACE}:default") == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_size_eta_equal_to_now_is_due(monkeypatch):
    fixed_now = 1_722_600_000_000
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: fixed_now)

    client = redis.Redis.from_url(redis_url)
    try:
        mid = str(uuid.uuid4())
        body = _encode(
            queue="default",
            options={"redis_message_id": mid, "eta": fixed_now},
            message_timestamp=fixed_now - 5_000,
        )
        client.rpush(f"{NAMESPACE}:default.DQ", mid)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid, body)
        mid_future = str(uuid.uuid4())
        body_future = _encode(
            queue="default",
            options={"redis_message_id": mid_future, "eta": fixed_now + 1},
            message_timestamp=fixed_now,
        )
        client.rpush(f"{NAMESPACE}:default.DQ", mid_future)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid_future, body_future)

        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0.0
    finally:
        client.close()


def test_job_queue_size_missing_eta_on_dq_skipped():
    client = redis.Redis.from_url(redis_url)
    try:
        mid = str(uuid.uuid4())
        body = _encode(
            queue="default",
            options={"redis_message_id": mid},
            message_timestamp=int(time.time() * 1000) - 60_000,
        )
        client.rpush(f"{NAMESPACE}:default.DQ", mid)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid, body)
        assert client.llen(f"{NAMESPACE}:default.DQ") == 1
        assert job_queue_size("default", broker_url=redis_url) == 0
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_size_corrupt_dq_body_skipped():
    client = redis.Redis.from_url(redis_url)
    try:
        mid = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default.DQ", mid)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid, b"not-json-{{{")
        _seed_live(client, "default", count=1)
        assert client.llen(f"{NAMESPACE}:default") == 1
        assert client.llen(f"{NAMESPACE}:default.DQ") == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
    finally:
        client.close()


def test_job_queue_size_never_uses_do_qsize(monkeypatch):
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    try:
        broker.declare_queue("default")
        broker.enqueue(
            Message(
                queue_name="default",
                actor_name="do_work",
                args=(),
                kwargs={},
                options={},
            )
        )
        client = broker.client
        mid = str(uuid.uuid4())
        body = _encode(queue="default", options={"redis_message_id": mid})
        client.hset(f"{NAMESPACE}:default.msgs", mid, body)
        acks_key = f"{NAMESPACE}:__acks__.{broker.broker_id}.default"
        client.sadd(acks_key, mid)

        assert client.llen(f"{NAMESPACE}:default") == 1
        assert client.hlen(f"{NAMESPACE}:default.msgs") == 2
        assert client.scard(acks_key) == 1

        assert broker.do_qsize("default") == 3

        dispatch_commands: list[str] = []
        real_dispatch = broker._dispatch

        def tracking_dispatch(command):
            dispatch_commands.append(command)
            return real_dispatch(command)

        monkeypatch.setattr(broker, "_dispatch", tracking_dispatch)

        assert job_queue_size("default", broker=broker) == 1
        assert job_queue_latency("default", broker=broker) < 1.0
        assert "qsize" not in dispatch_commands
        eval_calls = {"n": 0}
        real_from_url = redis.Redis.from_url

        def tracking_from_url(url, **kwargs):
            sample = real_from_url(url, **kwargs)
            real_eval = sample.eval

            def eval_(*args, **kwargs):
                eval_calls["n"] += 1
                return real_eval(*args, **kwargs)

            monkeypatch.setattr(sample, "eval", eval_)
            return sample

        monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert eval_calls["n"] == 0
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_size_redis_command_keys_are_waiting_structures_only(monkeypatch):
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=1, age_s=30)
        _seed_delayed(client, "default", eta_offset_s=-15)
        _seed_delayed(client, "default", eta_offset_s=60)
        _seed_working(client, "default")
        _seed_xq(client, "default")

        def _as_str_key(key):
            if isinstance(key, bytes):
                return key.decode("utf-8")
            return str(key)

        recorded: list[str] = []
        forbidden_methods: list[str] = []
        real_from_url = redis.Redis.from_url

        def tracking_from_url(url, **kwargs):
            sample = real_from_url(url, **kwargs)
            for method_name in ("llen", "lrange", "lindex", "hget", "hmget"):
                real_method = getattr(sample, method_name)

                def make_wrapper(real=real_method):
                    def wrapper(key, *args, **kwargs):
                        recorded.append(_as_str_key(key))
                        return real(key, *args, **kwargs)

                    return wrapper

                setattr(sample, method_name, make_wrapper())

            for method_name in ("scard", "zcard", "eval"):
                real_method = getattr(sample, method_name)

                def make_forbidden(name=method_name, real=real_method):
                    def wrapper(*args, **kwargs):
                        forbidden_methods.append(name)
                        return real(*args, **kwargs)

                    return wrapper

                setattr(sample, method_name, make_forbidden())

            real_execute = sample.execute_command

            def execute_command(*args, **kwargs):
                cmd = args[0] if args else None
                if isinstance(cmd, bytes):
                    cmd = cmd.decode("utf-8")
                if isinstance(cmd, str) and cmd.upper() in {
                    "SCARD",
                    "ZCARD",
                    "EVAL",
                    "EVALSHA",
                }:
                    forbidden_methods.append(f"execute_command:{cmd.upper()}")
                return real_execute(*args, **kwargs)

            monkeypatch.setattr(sample, "execute_command", execute_command)
            return sample

        monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)

        assert job_queue_size("default", broker_url=redis_url) == 2
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            30, abs=5
        )

        assert any(k == f"{NAMESPACE}:default" for k in recorded)
        assert any(k == f"{NAMESPACE}:default.DQ" for k in recorded)
        assert any(k == f"{NAMESPACE}:default.msgs" for k in recorded)
        assert any(k == f"{NAMESPACE}:default.DQ.msgs" for k in recorded)
        assert not any(".XQ" in k for k in recorded)
        assert not any("__acks__" in k for k in recorded)
        assert forbidden_methods == []
    finally:
        client.close()


def test_job_queue_size_due_delayed_hmget_batching_across_boundary(monkeypatch):
    batch = dramatiq_macro._HMGET_BATCH
    assert batch >= 2
    client = redis.Redis.from_url(redis_url)
    try:
        for _ in range(batch):
            _seed_delayed(client, "default", eta_offset_s=120)
        _seed_delayed(client, "default", eta_offset_s=-40)
        assert client.llen(f"{NAMESPACE}:default.DQ") == batch + 1

        hmget_calls: list[int] = []
        real_from_url = redis.Redis.from_url

        def tracking_from_url(url, **kwargs):
            sample = real_from_url(url, **kwargs)
            real_hmget = sample.hmget

            def hmget(key, *fields, **kw):
                hmget_calls.append(len(fields))
                return real_hmget(key, *fields, **kw)

            monkeypatch.setattr(sample, "hmget", hmget)
            return sample

        monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)

        assert job_queue_size("default", broker_url=redis_url) == 1
        assert len(hmget_calls) >= 2
        assert hmget_calls[0] == batch
        assert sum(hmget_calls) >= batch + 1
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            40, abs=5
        )
    finally:
        client.close()


def test_job_queue_size_caps_dq_walk_and_omits_due_past_the_limit(monkeypatch):
    limit = dramatiq_macro._DQ_WALK_LIMIT
    client = redis.Redis.from_url(redis_url)
    try:
        now_ms = int(time.time() * 1000)
        future = now_ms + 3_600_000
        due = now_ms - 40_000
        pipe = client.pipeline()
        ids = []
        for i in range(limit):
            mid = f"future{i}"
            ids.append(mid)
            pipe.hset(
                f"{NAMESPACE}:default.DQ.msgs",
                mid,
                json.dumps({"options": {"eta": future}, "message_timestamp": now_ms}),
            )
        pipe.rpush(f"{NAMESPACE}:default.DQ", *ids)
        pipe.hset(
            f"{NAMESPACE}:default.DQ.msgs",
            "due-past-cap",
            json.dumps({"options": {"eta": due}, "message_timestamp": now_ms}),
        )
        pipe.rpush(f"{NAMESPACE}:default.DQ", "due-past-cap")
        pipe.execute()

        ranges: list[tuple[int, int]] = []
        real_from_url = redis.Redis.from_url

        def tracking_from_url(url, **kwargs):
            sample = real_from_url(url, **kwargs)
            real_lrange = sample.lrange

            def lrange(key, start, end):
                ranges.append((start, end))
                return real_lrange(key, start, end)

            monkeypatch.setattr(sample, "lrange", lrange)
            return sample

        monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
        assert job_queue_size("default", broker_url=redis_url) == 0
        assert ranges == [(0, limit - 1)]
    finally:
        client.close()


def test_dq_wave_cache_does_not_reuse_stats_across_broker_urls():
    url0 = redis_url
    url1 = redis_url.rsplit("/", 1)[0] + "/1"
    client0 = redis.Redis.from_url(url0)
    client1 = redis.Redis.from_url(url1)
    try:
        client0.flushdb()
        client1.flushdb()
        _seed_delayed(client0, "default", eta_offset_s=-10)
        _seed_delayed(client1, "default", eta_offset_s=-10)
        _seed_delayed(client1, "default", eta_offset_s=-20)
        dramatiq_macro.before_sample_job_queues()
        try:
            assert job_queue_size("default", broker_url=url0) == 1
            assert job_queue_size("default", broker_url=url1) == 2
        finally:
            dramatiq_macro.after_sample_job_queues()
    finally:
        client0.flushdb()
        client1.flushdb()
        client0.close()
        client1.close()


def test_a_dq_walk_during_which_a_round_ends_is_not_kept_for_the_next_round():
    walks = []

    class Client:
        def lrange(self, key, start, end):
            walks.append(key)
            dramatiq_macro.after_sample_job_queues()
            dramatiq_macro.before_sample_job_queues()
            return []

    dramatiq_macro.before_sample_job_queues()
    try:
        for _ in range(2):
            dramatiq_macro._redis_dq_stats(Client(), "dramatiq", "default", 0, "app")
    finally:
        dramatiq_macro.after_sample_job_queues()

    assert walks == ["dramatiq:default.DQ", "dramatiq:default.DQ"]


def test_dq_walk_is_memoized_for_one_sample_wave(monkeypatch):
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=-40)
        lrange_calls = [0]
        real_from_url = redis.Redis.from_url

        def tracking_from_url(url, **kwargs):
            sample = real_from_url(url, **kwargs)
            real_lrange = sample.lrange

            def lrange(key, start, end):
                lrange_calls[0] += 1
                return real_lrange(key, start, end)

            monkeypatch.setattr(sample, "lrange", lrange)
            return sample

        monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
        dramatiq_macro.before_sample_job_queues()
        try:
            assert job_queue_size("default", broker_url=redis_url) == 1
            assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
                40, abs=5
            )
            assert lrange_calls[0] == 1
        finally:
            dramatiq_macro.after_sample_job_queues()

        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            40, abs=5
        )
        assert lrange_calls[0] == 3
    finally:
        client.close()


def test_sample_redis_sets_socket_timeouts(monkeypatch):
    seen: dict[str, object] = {}
    real_from_url = redis.Redis.from_url

    def tracking_from_url(url, **kwargs):
        seen.update(kwargs)
        return real_from_url(url, **kwargs)

    monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
    assert job_queue_size("default", broker_url=redis_url) == 0
    assert seen["socket_timeout"] == dramatiq_macro._SAMPLE_REDIS_TIMEOUT
    assert seen["socket_connect_timeout"] == dramatiq_macro._SAMPLE_REDIS_TIMEOUT


def test_job_queue_size_multi_queue_due_and_live_unequal():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2)
        _seed_delayed(client, "default", eta_offset_s=-10)
        _seed_delayed(client, "default", eta_offset_s=50)
        _seed_live(client, "mailer", count=1)
        _seed_delayed(client, "mailer", eta_offset_s=-5)
        _seed_delayed(client, "mailer", eta_offset_s=-8)
        assert client.llen(f"{NAMESPACE}:default") == 2
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert client.llen(f"{NAMESPACE}:mailer") == 1
        assert client.llen(f"{NAMESPACE}:mailer.DQ") == 2
        assert job_queue_size("default", broker_url=redis_url) == 3
        assert job_queue_size("mailer", broker_url=redis_url) == 3
        assert job_queue_size("default", "mailer", broker_url=redis_url) == 6
    finally:
        client.close()


def test_job_queue_size_queue_name_with_dots():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "email.priority", count=2)
        _seed_delayed(client, "email.priority", eta_offset_s=-12)
        assert client.llen(f"{NAMESPACE}:email.priority") == 2
        assert client.llen(f"{NAMESPACE}:email.priority.DQ") == 1
        assert job_queue_size("email.priority", broker_url=redis_url) == 3
        assert job_queue_size("email", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_size_canonicalizes_xq_suffix():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2)
        _seed_xq(client, "default")
        assert job_queue_size("default.XQ", "default.XQ", broker_url=redis_url) == 2
        assert client.zcard(f"{NAMESPACE}:default.XQ") == 1
    finally:
        client.close()


def test_job_queue_size_invalid_eta_type_skipped():
    client = redis.Redis.from_url(redis_url)
    try:
        mid = str(uuid.uuid4())
        body = _encode(
            queue="default",
            options={"redis_message_id": mid, "eta": "not-a-number"},
            message_timestamp=int(time.time() * 1000) - 60_000,
        )
        client.rpush(f"{NAMESPACE}:default.DQ", mid)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid, body)
        _seed_live(client, "default", count=1)
        assert client.llen(f"{NAMESPACE}:default.DQ") == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) < 1.0
    finally:
        client.close()


def test_a_time_that_is_an_infinite_number_is_skipped_in_the_size_and_the_latency():
    client = redis.Redis.from_url(redis_url)
    try:
        delayed = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default.DQ", delayed)
        client.hset(
            f"{NAMESPACE}:default.DQ.msgs",
            delayed,
            _encode(options={"redis_message_id": delayed, "eta": float("inf")}),
        )
        head = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default", head)
        client.hset(
            f"{NAMESPACE}:default.msgs",
            head,
            _encode(options={"redis_message_id": head}, message_timestamp=float("inf")),
        )
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


@pytest.mark.parametrize("beyond", [10**400, -(10**400), 2**63, -(2**63)])
def test_a_time_that_is_a_number_beyond_any_clock_is_skipped_in_the_size_and_the_latency(
    beyond,
):
    client = redis.Redis.from_url(redis_url)
    try:
        delayed = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default.DQ", delayed)
        client.hset(
            f"{NAMESPACE}:default.DQ.msgs",
            delayed,
            _encode(options={"redis_message_id": delayed, "eta": beyond}),
        )
        head = str(uuid.uuid4())
        client.rpush(f"{NAMESPACE}:default", head)
        client.hset(
            f"{NAMESPACE}:default.msgs",
            head,
            _encode(options={"redis_message_id": head}, message_timestamp=beyond),
        )
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0
    finally:
        client.close()


def test_job_queue_latency_missing_or_future_message_timestamp_is_zero(monkeypatch):
    fixed_now = 1_722_600_000_000
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: fixed_now)
    client = redis.Redis.from_url(redis_url)
    try:
        mid_missing = str(uuid.uuid4())
        body_missing = json.dumps(
            {
                "queue_name": "default",
                "actor_name": "do_work",
                "args": [],
                "kwargs": {},
                "options": {"redis_message_id": mid_missing},
                "message_id": mid_missing,
                "message_timestamp": None,
            }
        ).encode("utf-8")
        decoded = Message.decode(body_missing)
        assert decoded.message_timestamp is None
        client.rpush(f"{NAMESPACE}:default", mid_missing)
        client.hset(f"{NAMESPACE}:default.msgs", mid_missing, body_missing)
        assert client.llen(f"{NAMESPACE}:default") == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0.0

        client.flushdb()
        mid_future = str(uuid.uuid4())
        body_future = _encode(
            queue="default",
            options={"redis_message_id": mid_future},
            message_timestamp=fixed_now + 60_000,
        )
        client.rpush(f"{NAMESPACE}:default", mid_future)
        client.hset(f"{NAMESPACE}:default.msgs", mid_future, body_future)
        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == 0.0
    finally:
        client.close()


def test_job_queue_size_json_fallback_when_message_decode_fails(monkeypatch):
    client = redis.Redis.from_url(redis_url)
    try:
        fixed_now = 1_722_600_000_000
        monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: fixed_now)
        mid = str(uuid.uuid4())
        payload = json.dumps(
            {
                "queue_name": "default",
                "actor_name": "do_work",
                "args": [],
                "kwargs": {},
                "options": {"redis_message_id": mid, "eta": fixed_now - 10_000},
                "message_id": mid,
                "message_timestamp": fixed_now - 20_000,
            }
        ).encode("utf-8")
        client.rpush(f"{NAMESPACE}:default.DQ", mid)
        client.hset(f"{NAMESPACE}:default.DQ.msgs", mid, payload)

        def boom_decode(raw):
            raise RuntimeError("decode boom")

        monkeypatch.setattr(Message, "decode", staticmethod(boom_decode))

        assert job_queue_size("default", broker_url=redis_url) == 1
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            10.0, abs=0.01
        )
    finally:
        client.close()


def test_job_queue_size_waiting_only_mixed_structure():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2, age_s=40)
        _seed_delayed(client, "default", eta_offset_s=-25)
        _seed_delayed(client, "default", eta_offset_s=90)
        _seed_working(client, "default")
        _seed_xq(client, "default")

        assert client.llen(f"{NAMESPACE}:default") == 2
        assert client.llen(f"{NAMESPACE}:default.DQ") == 2
        assert client.scard(f"{NAMESPACE}:__acks__.worker-1.default") == 1
        assert client.zcard(f"{NAMESPACE}:default.XQ") == 1

        assert job_queue_size("default", broker_url=redis_url) == 3
        assert job_queue_latency("default", broker_url=redis_url) == pytest.approx(
            40, abs=5
        )
    finally:
        client.close()


def test_job_queue_size_uses_injected_broker_namespace():
    broker = RedisBroker(url=redis_url, namespace="appns")
    try:
        _seed_live(broker.client, "default", count=2, namespace="appns")
        assert job_queue_size("default", broker=broker) == 2
        assert job_queue_size("default", broker_url=redis_url) == 0
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_size_explicit_namespace_overrides_broker_namespace():
    broker = RedisBroker(url=redis_url, namespace="appns")
    try:
        _seed_live(broker.client, "default", count=2, namespace="override")
        assert job_queue_size("default", broker=broker, namespace="override") == 2
        assert job_queue_size("default", broker=broker) == 0
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_size_env_namespace_with_broker_url(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_NAMESPACE", "envns")
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", count=2, namespace="envns")
        assert job_queue_size("default", broker_url=redis_url) == 2
        assert job_queue_size("default", broker_url=redis_url, namespace="other") == 0
    finally:
        client.close()


def test_job_queue_size_real_redis_broker_future_delay_excluded():
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    try:
        broker.declare_queue("default")
        broker.enqueue(
            Message(
                queue_name="default",
                actor_name="do_work",
                args=(1,),
                kwargs={},
                options={},
            )
        )
        broker.enqueue(
            Message(
                queue_name="default",
                actor_name="do_work",
                args=(2,),
                kwargs={},
                options={},
            ),
            delay=120_000,
        )
        assert broker.client.llen(f"{NAMESPACE}:default") == 1
        assert broker.client.llen(f"{NAMESPACE}:default.DQ") == 1
        assert job_queue_size("default", broker=broker) == 1
        assert job_queue_size("default", broker_url=redis_url) == 1
    finally:
        broker.client.flushdb()
        broker.close()


def test_job_queue_latency_requires_queues():
    with pytest.raises(MissingQueueError):
        job_queue_latency(broker_url=redis_url)


def test_job_queue_size_blank_queue_names_raise():
    with pytest.raises(MissingQueueError):
        job_queue_size("  ", "", broker_url=redis_url)


def test_redis_broker_missing_client_raises():
    FakeRedisBroker = type(
        "RedisBroker",
        (),
        {
            "__module__": "dramatiq.brokers.redis",
            "client": None,
            "namespace": "dramatiq",
        },
    )
    with pytest.raises(ValueError, match="no client"):
        job_queue_size("default", broker=FakeRedisBroker())


@pytest.mark.asyncio
async def test_async_job_queue_size_and_latency():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "default", age_s=100, count=2)
        assert await async_job_queue_size("default", broker_url=redis_url) == 2
        assert await async_job_queue_latency(
            "default", broker_url=redis_url
        ) == pytest.approx(100, abs=5)
    finally:
        client.close()


@pytest.mark.asyncio
async def test_async_job_queue_size_requires_queues():
    with pytest.raises(MissingQueueError):
        await async_job_queue_size(broker_url=redis_url)


@pytest.mark.asyncio
async def test_async_broker_xor_broker_url():
    broker = RedisBroker(url=redis_url, namespace=NAMESPACE)
    try:
        with pytest.raises(ValueError, match="both 'broker' and 'broker_url'"):
            await async_job_queue_size("default", broker=broker, broker_url=redis_url)
        with pytest.raises(ValueError, match="both 'broker' and 'broker_url'"):
            await async_job_queue_latency(
                "default", broker=broker, broker_url=redis_url
            )
    finally:
        broker.close()


def test_a_blank_variable_of_the_broker_ladder_is_absent(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("AMQP_URL", "  ")
    monkeypatch.setenv("REDIS_URL", " redis://redis-url/0 ")

    assert dramatiq_macro._resolve_broker_url(None) == "redis://redis-url/0"


def test_resolve_broker_url_multi_key_precedence(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("OPENREDIS_URL", "redis://openredis/0")
    monkeypatch.setenv("REDISCLOUD_URL", "redis://rediscloud/0")
    monkeypatch.setenv("REDISTOGO_URL", "redis://redistogo/0")
    monkeypatch.setenv("REDIS_URL", "redis://redis-url/0")
    monkeypatch.setenv("REDIS_TLS_URL", "rediss://redis-tls/0")
    monkeypatch.setenv("CLOUDAMQP_URL", "amqp://cloudamqp")
    monkeypatch.setenv("RABBITMQ_BIGWIG_URL", "amqp://bigwig")
    monkeypatch.setenv("RABBITMQ_URL", "amqp://rabbitmq-url")
    monkeypatch.setenv("AMQP_URL", "amqp://amqp-url")
    assert dramatiq_macro._resolve_broker_url(None) == "amqp://amqp-url"

    monkeypatch.delenv("AMQP_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "amqp://rabbitmq-url"

    monkeypatch.delenv("RABBITMQ_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "amqp://bigwig"

    monkeypatch.delenv("RABBITMQ_BIGWIG_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "amqp://cloudamqp"

    monkeypatch.delenv("CLOUDAMQP_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "rediss://redis-tls/0"

    monkeypatch.delenv("REDIS_TLS_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "redis://redis-url/0"

    monkeypatch.delenv("REDIS_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "redis://redistogo/0"

    monkeypatch.delenv("REDISTOGO_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "redis://rediscloud/0"

    monkeypatch.delenv("REDISCLOUD_URL")
    assert dramatiq_macro._resolve_broker_url(None) == "redis://openredis/0"


def test_resolve_broker_url_explicit_wins_over_env(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("AMQP_URL", "amqp://from-env")
    monkeypatch.setenv("REDIS_URL", "redis://from-env/0")
    assert (
        dramatiq_macro._resolve_broker_url("redis://explicit/1") == "redis://explicit/1"
    )


def test_hirefire_dramatiq_url_is_plan_only_not_macro_ladder(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "redis://hirefire-override/0")
    monkeypatch.setenv("REDIS_URL", "redis://platform/0")
    assert dramatiq_macro._resolve_broker_url(None) == "redis://platform/0"
    assert dramatiq_macro.plan_connection_options() == {
        "broker_url": "redis://hirefire-override/0"
    }


def test_url_owned_client_closed_after_sampling_error(monkeypatch):
    closed = {"n": 0}
    real_from_url = redis.Redis.from_url

    def tracking_from_url(url, **kwargs):
        client = real_from_url(url, **kwargs)
        original_close = client.close
        original_llen = client.llen

        def llen(key):
            raise redis.exceptions.RedisError("forced mid-sample failure")

        def close():
            closed["n"] += 1
            return original_close()

        monkeypatch.setattr(client, "llen", llen)
        monkeypatch.setattr(client, "close", close)
        assert original_llen is not None
        return client

    monkeypatch.setattr(dramatiq_macro.redis.Redis, "from_url", tracking_from_url)
    with pytest.raises(redis.exceptions.RedisError):
        job_queue_size("default", broker_url=redis_url)
    assert closed["n"] == 1


def test_unreachable_redis_raises():
    with pytest.raises((redis.exceptions.RedisError, OSError)):
        job_queue_size("default", broker_url="redis://127.0.0.1:1/0")
    with pytest.raises((redis.exceptions.RedisError, OSError)):
        job_queue_latency("default", broker_url="redis://127.0.0.1:1/0")


@pytest.fixture
def global_broker(monkeypatch):
    def use(broker):
        monkeypatch.setattr(dramatiq.broker, "global_broker", broker)
        return broker

    return use


def _enqueue_times(broker):
    return [
        item
        for item in broker.middleware
        if isinstance(item, dramatiq_macro.EnqueueTime)
    ]


def test_attach_adds_the_enqueue_time_middleware_to_the_broker_of_the_app_once(
    global_broker,
):
    broker = global_broker(StubBroker())

    for _ in range(3):
        dramatiq_macro.attach()

    assert len(_enqueue_times(broker)) == 1
    assert broker.middleware[-1] is _enqueue_times(broker)[0]


def test_attach_follows_a_broker_that_the_app_sets_later(global_broker):
    global_broker(None)
    dramatiq_macro.attach()
    first = global_broker(StubBroker())
    dramatiq_macro.attach()
    second = global_broker(StubBroker())
    dramatiq_macro.attach()
    global_broker(first)
    dramatiq_macro.attach()

    assert len(_enqueue_times(first)) == 1
    assert len(_enqueue_times(second)) == 1


def test_attach_without_a_broker_of_the_app_creates_none(global_broker):
    global_broker(None)

    dramatiq_macro.attach()

    assert dramatiq.broker.global_broker is None


def test_a_forked_child_attaches_to_the_broker_of_the_app(global_broker):
    broker = global_broker(StubBroker())

    dramatiq_macro.reinit_after_fork()

    assert len(_enqueue_times(broker)) == 1


def test_a_message_that_enters_the_main_queue_is_stamped_and_a_delayed_one_is_not(
    global_broker,
):
    broker = global_broker(RedisBroker(url=redis_url, namespace=NAMESPACE))
    dramatiq_macro.attach()
    try:
        broker.declare_queue("default")
        before = int(time.time() * 1000)

        sent = broker.enqueue(_message("default"))
        delayed = broker.enqueue(_message("default"), delay=60_000)

        assert before <= sent.options[dramatiq_macro.ENQUEUED_AT] <= before + 5_000
        assert dramatiq_macro.ENQUEUED_AT not in delayed.options
    finally:
        broker.close()


@pytest.mark.parametrize(
    "message",
    [
        SimpleNamespace(options=MappingProxyType({})),
        SimpleNamespace(options=None),
        SimpleNamespace(),
    ],
)
def test_enqueue_time_ignores_immutable_or_non_mapping_message_options(message):
    dramatiq_macro.EnqueueTime().before_enqueue(None, message, None)


def test_latency_reads_the_enqueue_time_of_a_message_before_its_first_timestamp():
    client = redis.Redis.from_url(redis_url)
    try:
        now_ms = int(time.time() * 1000)
        mid = str(uuid.uuid4())
        body = _encode(
            options={
                "redis_message_id": mid,
                dramatiq_macro.ENQUEUED_AT: now_ms - 5_000,
            },
            message_timestamp=now_ms - 3_600_000,
        )
        client.rpush(f"{NAMESPACE}:default", mid)
        client.hset(f"{NAMESPACE}:default.msgs", mid, body)

        latency = job_queue_latency("default", broker_url=redis_url)

        assert latency == pytest.approx(5, abs=3)
    finally:
        client.close()


def test_a_delayed_message_that_a_worker_moved_to_the_queue_waits_from_that_move(
    global_broker,
):
    queue = f"hf_delayed_{uuid.uuid4().hex[:8]}"
    broker = global_broker(RedisBroker(url=redis_url, namespace=NAMESPACE))
    dramatiq_macro.attach()
    release = threading.Event()

    @dramatiq.actor(broker=broker, queue_name=queue, max_retries=0)
    def hold():
        release.wait(30)

    @dramatiq.actor(broker=broker, queue_name=queue, max_retries=0)
    def work():
        pass

    hold.send()
    hold.send()
    first_enqueued = int(time.time() * 1000) - 3_600_000
    broker.enqueue(
        Message(
            queue_name=queue,
            actor_name="work",
            args=(),
            kwargs={},
            options={},
            message_timestamp=first_enqueued,
        ),
        delay=200,
    )
    worker = dramatiq.Worker(broker, worker_threads=1)
    worker.start()
    try:

        def moved_to_head():
            if broker.client.llen(f"{NAMESPACE}:{queue}.DQ") != 0:
                return False
            if broker.client.llen(f"{NAMESPACE}:{queue}") != 1:
                return False
            mid = broker.client.lindex(f"{NAMESPACE}:{queue}", 0)
            if not mid:
                return False
            body = broker.client.hget(f"{NAMESPACE}:{queue}.msgs", mid)
            decoded = dramatiq_macro._decode_message(body)
            return getattr(decoded, "actor_name", None) == "work"

        wait_until(moved_to_head, seconds=10.0)

        assert job_queue_size(queue, broker=broker) == 1
        assert job_queue_latency(queue, broker=broker) < 30
    finally:
        release.set()
        worker.stop(timeout=5_000)
        broker.close()


def _message(queue):
    return Message(
        queue_name=queue, actor_name="do_work", args=(), kwargs={}, options={}
    )


def test_unsupported_broker_type_raises():
    with pytest.raises(ValueError, match="Unsupported Dramatiq broker"):
        job_queue_size("default", broker=MagicMock())


def test_a_class_that_only_has_the_name_of_a_broker_class_is_rejected():
    class RedisBroker:
        client = MagicMock()

    with pytest.raises(ValueError, match="Unsupported Dramatiq broker"):
        job_queue_size("default", broker=RedisBroker())


def test_a_subclass_of_the_redis_broker_is_sampled():
    class AppBroker(RedisBroker):
        pass

    class TenantBroker(AppBroker):
        pass

    broker = TenantBroker(url=redis_url, namespace=NAMESPACE)
    try:
        _seed_live(broker.client, "default", age_s=30)

        assert job_queue_size("default", broker=broker) == 1
        assert job_queue_latency("default", broker=broker) == pytest.approx(30, abs=5)
    finally:
        broker.close()


def test_a_subclass_of_the_rabbitmq_broker_is_sampled():
    class AppBroker(RabbitmqBroker):
        pass

    queue = f"hf_dramatiq_subclass_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    broker = AppBroker(url=amqp_url, confirm_delivery=True)
    try:
        broker.declare_queue(queue)
        broker.enqueue(
            Message(
                queue_name=queue, actor_name="do_work", args=(), kwargs={}, options={}
            )
        )

        assert job_queue_size(queue, broker=broker) == 1
    finally:
        broker.close()
        _rmq_cleanup(queue)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("amqp://guest:guest@localhost/", "rabbitmq"),
        ("amqps://guest:guest@localhost/", "rabbitmq"),
        ("amqp+ssl://guest@host/", "rabbitmq"),
        ("redis://localhost:6379/0", "redis"),
        ("rediss://localhost:6379/0", "redis"),
        ("unix:///tmp/redis.sock", "redis"),
        ("unix:///var/run/amqp/redis.sock", "redis"),
    ],
)
def test_url_kind_detects_broker_scheme(url, expected):
    assert dramatiq_macro._url_kind(url) == expected


def test_resolve_namespace_precedence(monkeypatch):
    _clear_broker_env(monkeypatch)
    broker = MagicMock()
    broker.namespace = "from-broker"
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_NAMESPACE", "from-env")
    assert dramatiq_macro._resolve_namespace("explicit", broker) == "explicit"
    assert dramatiq_macro._resolve_namespace(None, broker) == "from-broker"
    assert dramatiq_macro._resolve_namespace(None, None) == "from-env"
    for blank in (None, "", "  "):
        broker.namespace = blank
        assert dramatiq_macro._resolve_namespace(None, broker) == "from-env"
    monkeypatch.delenv("HIREFIRE_DRAMATIQ_NAMESPACE")
    assert dramatiq_macro._resolve_namespace(None, None) == "dramatiq"


def test_without_a_url_the_local_broker_is_rabbitmq_when_pika_is_installed(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setattr(dramatiq_macro, "PIKA_AVAILABLE", True)

    assert (
        dramatiq_macro._resolve_broker_url(None) == "amqp://guest:guest@localhost:5672"
    )


def test_without_a_url_the_local_broker_is_redis_when_pika_is_missing(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setattr(dramatiq_macro, "PIKA_AVAILABLE", False)

    assert dramatiq_macro._resolve_broker_url(None) == "redis://localhost:6379/0"


def test_a_redis_url_without_the_redis_package_fails_the_sample_with_a_reason(
    monkeypatch,
):
    monkeypatch.setattr(dramatiq_macro, "redis", None)

    with pytest.raises(RuntimeError, match="redis package is required"):
        job_queue_size("default", broker_url=redis_url)


def test_an_amqp_url_without_pika_fails_the_sample_with_a_reason(monkeypatch):
    monkeypatch.setattr(dramatiq_macro, "pika", None)

    with pytest.raises(RuntimeError, match="pika package is required"):
        job_queue_latency("default", broker_url=amqp_url)


def test_rabbitmq_broker_missing_parameters_raises():
    FakeRabbit = type(
        "RabbitmqBroker",
        (),
        {"__module__": "dramatiq.brokers.rabbitmq", "parameters": None},
    )
    with pytest.raises(ValueError, match="connection parameters"):
        job_queue_size("default", broker=FakeRabbit())


def _rmq_cleanup(queue: str) -> None:
    connection = pika.BlockingConnection(pika.URLParameters(amqp_url))
    try:
        channel = connection.channel()
        for name in (queue, f"{queue}.DQ", f"{queue}.XQ"):
            try:
                channel.queue_delete(name)
            except Exception:
                channel = connection.channel()
    finally:
        if connection.is_open:
            connection.close()


def test_rabbitmq_job_queue_size_main_ready_only():
    queue = f"hf_dramatiq_size_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    try:
        broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
        try:
            broker.declare_queue(queue)
            for _ in range(2):
                broker.enqueue(
                    Message(
                        queue_name=queue,
                        actor_name="do_work",
                        args=(),
                        kwargs={},
                        options={},
                    )
                )
            broker.enqueue(
                Message(
                    queue_name=queue,
                    actor_name="do_work",
                    args=(99,),
                    kwargs={},
                    options={},
                ),
                delay=60_000,
            )
            inspect_conn = pika.BlockingConnection(pika.URLParameters(amqp_url))
            try:
                ch = inspect_conn.channel()
                main_count = ch.queue_declare(
                    queue=queue, passive=True
                ).method.message_count
                dq_count = ch.queue_declare(
                    queue=f"{queue}.DQ", passive=True
                ).method.message_count
            finally:
                if inspect_conn.is_open:
                    inspect_conn.close()
            assert main_count == 2
            assert dq_count == 1
            assert job_queue_size(queue, broker_url=amqp_url) == 2
            assert job_queue_size(queue, "missing_no_such_q", broker_url=amqp_url) == 2
        finally:
            broker.close()
    finally:
        _rmq_cleanup(queue)


def test_a_pika_without_blocking_connection_reads_rabbitmq_with_connection(
    monkeypatch,
):
    queue = f"hf_dramatiq_conn_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    try:
        broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
        try:
            broker.declare_queue(queue)
            for _ in range(3):
                broker.enqueue(
                    Message(
                        queue_name=queue,
                        actor_name="do_work",
                        args=(),
                        kwargs={},
                        options={},
                    )
                )
            monkeypatch.delattr(dramatiq_macro.pika, "BlockingConnection")
            threads = set(threading.enumerate())
            try:
                assert (
                    job_queue_size(queue, "missing_no_such_q", broker_url=amqp_url) == 3
                )
                assert job_queue_latency(queue, broker_url=amqp_url) >= 0
                assert job_queue_size(queue, broker_url=amqp_url) == 3
            finally:
                monkeypatch.undo()

            wait_until(
                lambda: not (set(threading.enumerate()) - threads),
                seconds=5.0,
            )
        finally:
            broker.close()
    finally:
        _rmq_cleanup(queue)


def test_a_pika_without_blocking_connection_raises_the_failure_of_the_last_address(
    monkeypatch,
):
    failures = [AMQPConnectionError("first refused"), OSError("second refused")]

    def refuse(parameters, timeout):
        raise failures.pop(0)

    monkeypatch.delattr(dramatiq_macro.pika, "BlockingConnection")
    monkeypatch.setattr(dramatiq_macro.pika, "Connection", refuse)

    with pytest.raises(OSError, match="second refused"):
        dramatiq_macro._open_pika(["first", "second"])
    with pytest.raises(AMQPConnectionError, match="no connection parameters"):
        dramatiq_macro._open_pika([])


def test_rabbitmq_job_queue_latency_head_age_and_requeue():
    queue = f"hf_dramatiq_lat_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    try:
        broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
        try:
            broker.declare_queue(queue)
            now_ms = int(time.time() * 1000)
            broker.enqueue(
                Message(
                    queue_name=queue,
                    actor_name="do_work",
                    args=(),
                    kwargs={},
                    options={},
                    message_id=str(uuid.uuid4()),
                    message_timestamp=now_ms - 180_000,
                )
            )
            latency = job_queue_latency(queue, broker_url=amqp_url)
            assert_float_seconds(latency)
            assert latency == pytest.approx(180, abs=10)
            size = job_queue_size(queue, broker_url=amqp_url)
            assert_integer_count(size)
            assert size == 1
            assert job_queue_latency(queue, broker_url=amqp_url) == pytest.approx(
                180, abs=10
            )
        finally:
            broker.close()
    finally:
        _rmq_cleanup(queue)


def test_rabbitmq_missing_queue_size_and_latency_zero():
    assert job_queue_size("no_such_dramatiq_queue_xyz", broker_url=amqp_url) == 0
    assert job_queue_latency("no_such_dramatiq_queue_xyz", broker_url=amqp_url) == 0


def test_rabbitmq_missing_middle_queue_still_counts_siblings():
    q_a = f"hf_dramatiq_mid_a_{uuid.uuid4().hex[:8]}"
    q_b = f"hf_dramatiq_mid_b_{uuid.uuid4().hex[:8]}"
    missing = f"hf_dramatiq_mid_missing_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(q_a)
    try:
        _rmq_cleanup(q_b)
        try:
            broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
            try:
                broker.declare_queue(q_a)
                broker.declare_queue(q_b)
                for _ in range(2):
                    broker.enqueue(
                        Message(
                            queue_name=q_a,
                            actor_name="do_work",
                            args=(),
                            kwargs={},
                            options={},
                        )
                    )
                broker.enqueue(
                    Message(
                        queue_name=q_b,
                        actor_name="do_work",
                        args=(),
                        kwargs={},
                        options={},
                    )
                )
                assert job_queue_size(q_a, missing, q_b, broker_url=amqp_url) == 3
                assert job_queue_size(missing, q_b, broker_url=amqp_url) == 1
            finally:
                broker.close()
        finally:
            _rmq_cleanup(q_b)
    finally:
        _rmq_cleanup(q_a)


def test_rabbitmq_latency_requeues_even_when_body_corrupt():
    queue = f"hf_dramatiq_corrupt_{uuid.uuid4().hex[:8]}"
    connection = pika.BlockingConnection(pika.URLParameters(amqp_url))
    try:
        channel = connection.channel()
        channel.queue_declare(queue=queue, durable=False, auto_delete=True)
        channel.confirm_delivery()
        channel.basic_publish(
            exchange="",
            routing_key=queue,
            body=b"not-json-{{{",
            mandatory=True,
        )
        assert (
            channel.queue_declare(queue=queue, passive=True).method.message_count == 1
        )

        assert job_queue_latency(queue, broker_url=amqp_url) == 0
        assert job_queue_size(queue, broker_url=amqp_url) == 1
    finally:
        try:
            if connection.is_open:
                try:
                    channel = connection.channel()
                    channel.queue_delete(queue)
                except Exception:
                    pass
        finally:
            if connection.is_open:
                try:
                    connection.close()
                except Exception:
                    pass


def test_latency_samples_leave_the_head_message_of_a_quorum_queue_in_the_queue():
    queue = f"hf_dramatiq_quorum_{uuid.uuid4().hex[:8]}"
    connection = pika.BlockingConnection(pika.URLParameters(amqp_url))
    try:
        channel = connection.channel()
        channel.queue_declare(queue, durable=True, arguments={"x-queue-type": "quorum"})
        channel.confirm_delivery()
        channel.basic_publish("", queue, _encode(queue=queue))

        for _ in range(25):
            assert job_queue_latency(queue, broker_url=amqp_url) >= 0

        wait_until(lambda: job_queue_size(queue, broker_url=amqp_url) == 1)
    finally:
        connection.close()
        _rmq_cleanup(queue)


def test_rabbitmq_broker_injection():
    queue = f"hf_dramatiq_broker_inj_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    try:
        broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
        try:
            broker.declare_queue(queue)
            broker.enqueue(
                Message(
                    queue_name=queue,
                    actor_name="do_work",
                    args=(),
                    kwargs={},
                    options={},
                )
            )
            assert job_queue_size(queue, broker=broker) == 1
        finally:
            broker.close()
    finally:
        _rmq_cleanup(queue)


def test_rabbitmq_job_queue_size_multi_queue_and_empty():
    q_a = f"hf_dramatiq_mq_a_{uuid.uuid4().hex[:8]}"
    q_b = f"hf_dramatiq_mq_b_{uuid.uuid4().hex[:8]}"
    q_empty = f"hf_dramatiq_mq_empty_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(q_a)
    try:
        _rmq_cleanup(q_b)
        try:
            _rmq_cleanup(q_empty)
            try:
                broker = RabbitmqBroker(url=amqp_url, confirm_delivery=True)
                try:
                    broker.declare_queue(q_a)
                    broker.declare_queue(q_b)
                    broker.declare_queue(q_empty)
                    for _ in range(2):
                        broker.enqueue(
                            Message(
                                queue_name=q_a,
                                actor_name="do_work",
                                args=(),
                                kwargs={},
                                options={},
                            )
                        )
                    broker.enqueue(
                        Message(
                            queue_name=q_b,
                            actor_name="do_work",
                            args=(),
                            kwargs={},
                            options={},
                        )
                    )
                    broker.enqueue(
                        Message(
                            queue_name=q_a,
                            actor_name="do_work",
                            args=(1,),
                            kwargs={},
                            options={},
                        ),
                        delay=120_000,
                    )
                    assert job_queue_size(q_empty, broker_url=amqp_url) == 0
                    assert job_queue_size(q_a, broker_url=amqp_url) == 2
                    assert job_queue_size(q_b, broker_url=amqp_url) == 1
                    assert job_queue_size(q_a, q_b, q_empty, broker_url=amqp_url) == 3
                finally:
                    broker.close()
            finally:
                _rmq_cleanup(q_empty)
        finally:
            _rmq_cleanup(q_b)
    finally:
        _rmq_cleanup(q_a)


def test_rabbitmq_xq_not_counted_as_waiting():
    queue = f"hf_dramatiq_xq_{uuid.uuid4().hex[:8]}"
    _rmq_cleanup(queue)
    try:
        connection = pika.BlockingConnection(pika.URLParameters(amqp_url))
        try:
            channel = connection.channel()
            channel.queue_declare(queue=queue, durable=False, auto_delete=True)
            channel.queue_declare(queue=f"{queue}.XQ", durable=False, auto_delete=True)
            channel.confirm_delivery()
            channel.basic_publish(
                exchange="",
                routing_key=f"{queue}.XQ",
                body=_encode(
                    queue=queue,
                    message_timestamp=int(time.time() * 1000) - 120_000,
                ),
                mandatory=True,
            )
            xq_count = channel.queue_declare(
                queue=f"{queue}.XQ", passive=True
            ).method.message_count
            main_count = channel.queue_declare(
                queue=queue, passive=True
            ).method.message_count
            assert xq_count == 1
            assert main_count == 0
            assert job_queue_size(queue, broker_url=amqp_url) == 0
            assert job_queue_latency(queue, broker_url=amqp_url) == 0
        finally:
            if connection.is_open:
                connection.close()
    finally:
        _rmq_cleanup(queue)


def test_rabbitmq_samples_only_main_queue_names_not_dq_or_xq(monkeypatch):
    declared: list[tuple[str, bool]] = []
    got: list[tuple[str, bool]] = []
    nacked: list[tuple[int, bool]] = []

    class Method:
        message_count = 3
        delivery_tag = 1

    class Result:
        method = Method()

    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            declared.append((queue, passive))
            return Result()

        def basic_get(self, queue, auto_ack=False):
            got.append((queue, auto_ack))
            body = _encode(
                queue=queue,
                message_timestamp=int(time.time() * 1000) - 90_000,
            )
            return Method(), None, body

        def basic_nack(self, delivery_tag, requeue=False):
            nacked.append((delivery_tag, requeue))

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    def fake_blocking(parameters=None, **kwargs):
        return Connection()

    monkeypatch.setattr(dramatiq_macro.pika, "BlockingConnection", fake_blocking)

    assert job_queue_size("orders", "mail", broker_url=amqp_url) == 6
    assert job_queue_latency("orders", broker_url=amqp_url) == pytest.approx(90, abs=5)
    assert nacked == [(1, True)]

    assert {(name, passive) for name, passive in declared} == {
        ("orders", True),
        ("mail", True),
    }
    assert len(declared) == 2
    assert all(passive is True for _, passive in declared)
    assert got == [("orders", False)]
    assert not any(name.endswith((".DQ", ".XQ")) for name, _ in declared)
    assert not any(name.endswith((".DQ", ".XQ")) for name, _ in got)


def test_rabbitmq_multi_queue_latency_max(monkeypatch):
    ages = {"slow": 200, "fast": 40}
    got: list[str] = []
    nacked: list[tuple[int, bool]] = []

    class Method:
        def __init__(self, tag):
            self.delivery_tag = tag

    class Channel:
        is_closed = False
        _tag = 0

        def basic_get(self, queue, auto_ack=False):
            assert auto_ack is False
            got.append(queue)
            self._tag += 1
            body = _encode(
                queue=queue,
                message_timestamp=int(time.time() * 1000) - int(ages[queue] * 1000),
            )
            return Method(self._tag), None, body

        def basic_nack(self, delivery_tag, requeue=False):
            nacked.append((delivery_tag, requeue))

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    assert job_queue_latency("fast", "slow", broker_url=amqp_url) == pytest.approx(
        200, abs=5
    )
    assert set(got) == {"fast", "slow"}
    assert nacked == [(1, True), (2, True)]


def test_rabbitmq_url_owned_connection_closed(monkeypatch):
    closed = {"n": 0}

    class Method:
        message_count = 0

    class Result:
        method = Method()

    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            return Result()

        def basic_get(self, queue, auto_ack=False):
            return None, None, None

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            closed["n"] += 1
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    size = job_queue_size("default", broker_url=amqp_url)
    assert_integer_count(size)
    assert size == 0
    assert closed["n"] == 1
    closed["n"] = 0
    latency = job_queue_latency("default", broker_url=amqp_url)
    assert_float_seconds(latency)
    assert latency == 0
    assert closed["n"] == 1


def test_a_rabbitmq_connection_that_fails_to_close_does_not_fail_the_sample(
    monkeypatch,
):
    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            return SimpleNamespace(method=SimpleNamespace(message_count=3))

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            raise pika.exceptions.AMQPError("gone")

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    assert job_queue_size("default", broker_url=amqp_url) == 3


def test_a_rabbitmq_connection_that_is_closed_already_is_not_closed_again(monkeypatch):
    closes = []

    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            return SimpleNamespace(method=SimpleNamespace(message_count=3))

    class Connection:
        is_open = False

        def channel(self):
            return Channel()

        def close(self):
            closes.append(True)

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    assert job_queue_size("default", broker_url=amqp_url) == 3
    assert closes == []


def test_a_rabbitmq_channel_error_other_than_a_missing_queue_fails_the_latency_sample(
    monkeypatch,
):
    class Channel:
        is_closed = False

        def basic_get(self, queue, auto_ack=False):
            raise pika.exceptions.ChannelClosedByBroker(403, "ACCESS_REFUSED")

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    with pytest.raises(pika.exceptions.ChannelClosedByBroker):
        job_queue_latency("default", broker_url=amqp_url)


def test_rabbitmq_connect_fail_raises(monkeypatch):
    def boom(*args, **kwargs):
        raise pika.exceptions.AMQPConnectionError("refused")

    monkeypatch.setattr(dramatiq_macro.pika, "BlockingConnection", boom)
    with pytest.raises(pika.exceptions.AMQPConnectionError):
        job_queue_size("default", broker_url=amqp_url)
    with pytest.raises(pika.exceptions.AMQPConnectionError):
        job_queue_latency("default", broker_url=amqp_url)


def test_unreachable_amqp_raises():
    with pytest.raises((OSError, pika.exceptions.AMQPConnectionError)):
        job_queue_size("default", broker_url="amqp://guest:guest@127.0.0.1:1/")
    with pytest.raises((OSError, pika.exceptions.AMQPConnectionError)):
        job_queue_latency("default", broker_url="amqp://guest:guest@127.0.0.1:1/")


def test_rabbitmq_latency_always_rejects_even_when_reject_raises(monkeypatch):
    nacked: list[tuple[int, bool]] = []

    class Method:
        delivery_tag = 7

    class Channel:
        is_closed = False

        def basic_get(self, queue, auto_ack=False):
            body = _encode(
                queue=queue,
                message_timestamp=int(time.time() * 1000) - 30_000,
            )
            return Method(), None, body

        def basic_nack(self, delivery_tag, requeue=False):
            nacked.append((delivery_tag, requeue))
            raise RuntimeError("channel closed mid-reject")

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    assert job_queue_latency("default", broker_url=amqp_url) == pytest.approx(30, abs=5)
    assert nacked == [(7, True)]


class ChannelsOfABrokerWithoutTheQueueGone:
    def __init__(self):
        self.opened = 0
        self.asked = []

    def channel(self):
        self.opened += 1
        return self.Channel(self)

    class Channel:
        def __init__(self, connection):
            self.connection = connection
            self.is_closed = False

        def _ask(self, queue):
            if self.is_closed:
                raise pika.exceptions.ChannelWrongStateError("Channel is closed.")
            self.connection.asked.append(queue)
            if queue == "gone":
                self.is_closed = True
                raise pika.exceptions.ChannelClosedByBroker(
                    404, "NOT_FOUND - no queue 'gone' in vhost '/'"
                )

        def queue_declare(self, queue, passive=False):
            self._ask(queue)
            return SimpleNamespace(method=SimpleNamespace(message_count=4))

        def basic_get(self, queue, auto_ack=False):
            self._ask(queue)
            enqueued = dramatiq_macro._now_ms() - 30_000
            body = _encode(queue=queue, message_timestamp=enqueued)
            return SimpleNamespace(delivery_tag=7), None, body

        def basic_nack(self, delivery_tag, requeue=False):
            pass


def test_a_missing_rabbitmq_queue_counts_as_zero_and_the_next_queue_is_read_on_a_new_channel():
    connection = ChannelsOfABrokerWithoutTheQueueGone()

    size = dramatiq_macro._rabbitmq_job_queue_size(connection, ["gone", "alive"])

    assert size == 4
    assert connection.asked == ["gone", "alive"]
    assert connection.opened == 2


def test_a_missing_rabbitmq_queue_has_no_latency_and_the_next_queue_is_read_on_a_new_channel(
    monkeypatch,
):
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: 1_722_600_000_000)
    connection = ChannelsOfABrokerWithoutTheQueueGone()

    latency = dramatiq_macro._rabbitmq_job_queue_latency(connection, ["gone", "alive"])

    assert latency == 30.0
    assert connection.asked == ["gone", "alive"]
    assert connection.opened == 2


def test_a_missing_rabbitmq_queue_that_is_read_last_opens_no_second_channel():
    connection = ChannelsOfABrokerWithoutTheQueueGone()

    assert dramatiq_macro._rabbitmq_job_queue_size(connection, ["alive", "gone"]) == 4
    assert connection.opened == 1


def test_rabbitmq_channel_error_other_than_a_missing_queue_raises(monkeypatch):
    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            self.is_closed = True
            raise pika.exceptions.ChannelClosedByBroker(403, "ACCESS_REFUSED 404")

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    with pytest.raises(pika.exceptions.ChannelClosedByBroker):
        job_queue_size("default", broker_url=amqp_url)


def test_a_rabbitmq_404_for_a_queue_whose_node_is_down_fails_the_sample(
    monkeypatch, caplog
):
    caplog.set_level(logging.WARNING)
    down = (
        "NOT_FOUND - home node 'rabbit@b' of durable queue 'default' "
        "in vhost '/' is down or inaccessible"
    )

    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            self.is_closed = True
            raise pika.exceptions.ChannelClosedByBroker(404, down)

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    with pytest.raises(pika.exceptions.ChannelClosedByBroker) as error:
        job_queue_size("default", broker_url=amqp_url)

    assert error.value.reply_text == down
    assert "does not exist" not in caplog.text


def test_rabbitmq_generic_error_with_404_in_message_raises(monkeypatch):
    class Channel:
        is_closed = False

        def queue_declare(self, queue, passive=False):
            raise RuntimeError("unexpected 404 in an unrelated error")

    class Connection:
        is_open = True

        def channel(self):
            return Channel()

        def close(self):
            self.is_open = False

    monkeypatch.setattr(
        dramatiq_macro.pika, "BlockingConnection", lambda *a, **k: Connection()
    )

    with pytest.raises(RuntimeError, match="unrelated error"):
        job_queue_size("default", broker_url=amqp_url)


def test_the_macro_knows_whether_pika_is_installed():
    assert dramatiq_macro.PIKA_AVAILABLE is True
    try:
        with patch.dict(sys.modules, {"pika": None}):
            importlib.reload(dramatiq_macro)
            assert dramatiq_macro.PIKA_AVAILABLE is False
            assert dramatiq_macro.pika is None
    finally:
        importlib.reload(dramatiq_macro)
    assert dramatiq_macro.PIKA_AVAILABLE is True
    assert dramatiq_macro.pika is pika


def test_a_forked_child_starts_without_the_delayed_counts_of_its_parent(global_broker):
    global_broker(None)
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=-40)
        dramatiq_macro.before_sample_job_queues()
        try:
            assert job_queue_size("default", broker_url=redis_url) == 1
            dramatiq_macro.reinit_after_fork()
            _seed_delayed(client, "default", eta_offset_s=-40)
            assert job_queue_size("default", broker_url=redis_url) == 2
        finally:
            dramatiq_macro.after_sample_job_queues()
    finally:
        client.close()


def test_a_delayed_message_that_is_not_due_does_not_hide_a_due_one_behind_it():
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_delayed(client, "default", eta_offset_s=120)
        _seed_delayed(client, "default", eta_offset_s=-40)

        assert job_queue_size("default", broker_url=redis_url) == 1
    finally:
        client.close()


def test_redis_latency_is_the_age_of_the_head_message_in_seconds(monkeypatch):
    now = 1_722_600_000_000
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: now)
    client = redis.Redis.from_url(redis_url)
    try:
        client.rpush(f"{NAMESPACE}:default", "head")
        client.hset(
            f"{NAMESPACE}:default.msgs",
            "head",
            _encode(message_timestamp=now - 2_002_000),
        )

        assert job_queue_latency("default", broker_url=redis_url) == 2002.0
    finally:
        client.close()


def test_redis_latency_is_the_lateness_of_the_earliest_due_message_in_seconds(
    monkeypatch,
):
    now = 1_722_600_000_000
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: now)
    client = redis.Redis.from_url(redis_url)
    try:
        client.rpush(f"{NAMESPACE}:default.DQ", "late")
        client.hset(
            f"{NAMESPACE}:default.DQ.msgs",
            "late",
            _encode(options={"eta": now - 2_002_000}, message_timestamp=now),
        )

        assert job_queue_latency("default", broker_url=redis_url) == 2002.0
    finally:
        client.close()


def test_a_rabbitmq_message_stamped_after_now_has_no_latency(monkeypatch):
    now = 1_722_600_000_000
    monkeypatch.setattr(dramatiq_macro, "_now_ms", lambda: now)

    class Channel:
        is_closed = False

        def basic_get(self, queue, auto_ack=False):
            body = _encode(queue=queue, message_timestamp=now + 500)
            return SimpleNamespace(delivery_tag=7), None, body

        def basic_nack(self, delivery_tag, requeue=False):
            pass

    connection = SimpleNamespace(channel=Channel)

    assert dramatiq_macro._rabbitmq_job_queue_latency(connection, ["default"]) == 0.0


def _ping(url):
    client = dramatiq_macro._resolve_connection(
        broker_url=url, broker=None, namespace=None
    )["client"]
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
    with pytest.raises(
        redis.exceptions.ConnectionError, match="CERTIFICATE_VERIFY_FAILED"
    ):
        _ping(tls_redis.url)


def test_on_heroku_a_rediss_url_that_sets_ssl_cert_reqs_is_followed(
    tls_redis, monkeypatch
):
    monkeypatch.setenv("DYNO", "worker.1")

    with pytest.raises(
        redis.exceptions.ConnectionError, match="CERTIFICATE_VERIFY_FAILED"
    ):
        _ping(tls_redis.url + "?ssl_cert_reqs=required")


def test_every_name_that_the_macro_declares_public_exists():
    assert missing_public_names(dramatiq_macro) == []


def test_resolve_broker_url_treats_blank_explicit_url_as_unset_and_strips_whitespace(
    monkeypatch,
):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://from-env/0")

    assert dramatiq_macro._resolve_broker_url("   ") == "redis://from-env/0"
    assert (
        dramatiq_macro._resolve_broker_url("  redis://explicit/1  ")
        == "redis://explicit/1"
    )


def test_plan_connection_options_empty_without_env():
    assert dramatiq_macro.plan_connection_options() == {}


def test_plan_connection_options_url_and_blank(monkeypatch):
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "amqp://hf")
    assert dramatiq_macro.plan_connection_options() == {"broker_url": "amqp://hf"}

    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "   ")
    assert dramatiq_macro.plan_connection_options() == {}

    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "")
    assert dramatiq_macro.plan_connection_options() == {}


def test_plan_connection_options_do_not_inject_env_namespace(monkeypatch):
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_NAMESPACE", "appns")
    assert dramatiq_macro.plan_connection_options() == {}

    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "amqp://hf")
    assert dramatiq_macro.plan_connection_options() == {"broker_url": "amqp://hf"}


def test_sample_wave_hooks_open_and_close_dq_memo():
    assert dramatiq_macro.before_sample_job_queues is not hooks.before_sample_job_queues
    token = dramatiq_macro.before_sample_job_queues()
    assert token is True
    dramatiq_macro.after_sample_job_queues(token)
    dramatiq_macro.reinit_after_fork()


def test_the_macro_takes_the_strategies_and_options_the_server_sends():
    assert dramatiq_macro.supports_plan_strategy("jqs") is True
    assert dramatiq_macro.supports_plan_strategy("jql") is True
    assert dramatiq_macro.queues_required() is True
    assert hasattr(dramatiq_macro, "job_queue_working") is False
    assert dramatiq_macro.plan_options("jqs", {"skip_working": True}) == {}
    assert dramatiq_macro.plan_options("jqs", {}) == {}
    assert dramatiq_macro.plan_options("jql", {"skip_working": True}) == {}
    assert dramatiq_macro.plan_options("jql", None) == {}


def test_a_plan_sample_follows_the_broker_of_the_app(global_broker):
    class AppBroker(RedisBroker):
        pass

    for broker in (RedisBroker(url=redis_url), AppBroker(url=redis_url)):
        global_broker(broker)

        assert dramatiq_macro.plan_connection_options() == {"broker": broker}
        assert dramatiq_macro.plan_source(broker=broker) == (
            f"the {type(broker).__name__} of the app"
        )


def test_a_plan_sample_reads_the_url_of_the_plan_before_the_broker_of_the_app(
    global_broker, monkeypatch
):
    global_broker(RedisBroker(url=redis_url))
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", "redis://user:secret@hf/0")

    assert dramatiq_macro.plan_connection_options() == {
        "broker_url": "redis://user:secret@hf/0"
    }
    assert dramatiq_macro.plan_source(broker_url="redis://user:secret@hf/0") == (
        "redis://***@hf/0"
    )


def test_a_plan_sample_uses_the_app_broker_namespace_before_the_environment(
    global_broker, monkeypatch
):
    broker = global_broker(RedisBroker(url=redis_url, namespace="appns"))
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_NAMESPACE", "envns")

    assert dramatiq_macro.plan_connection_options() == {"broker": broker}
    try:
        broker.client.delete("appns:orders", "appns:orders.msgs")
        broker.client.delete("envns:orders", "envns:orders.msgs")
        broker.declare_queue("orders")
        broker.enqueue(
            Message(
                queue_name="orders", actor_name="work", args=(), kwargs={}, options={}
            )
        )

        sample_plan(
            {
                "name": "worker",
                "adapter": "dramatiq",
                "strategy": "jqs",
                "queues": ["orders"],
            }
        )

        assert list(
            HireFire.configuration.buffer.flush()["worker"]["jqs"].values()
        ) == [1]
    finally:
        broker.client.delete("appns:orders", "appns:orders.msgs")
        broker.close()


def test_a_plan_sample_uses_env_namespace_when_sampling_by_url(
    global_broker, monkeypatch
):
    global_broker(None)
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", redis_url)
    monkeypatch.setenv("HIREFIRE_DRAMATIQ_NAMESPACE", "envns")
    client = redis.Redis.from_url(redis_url)
    try:
        _seed_live(client, "orders", count=2, namespace="envns")

        sample_plan(
            {
                "name": "worker",
                "adapter": "dramatiq",
                "strategy": "jqs",
                "queues": ["orders"],
            }
        )

        assert list(
            HireFire.configuration.buffer.flush()["worker"]["jqs"].values()
        ) == [2]
    finally:
        client.delete("envns:orders", "envns:orders.msgs")
        client.close()


@pytest.mark.parametrize("broker", [None, StubBroker()])
def test_a_plan_sample_reads_the_environment_without_a_broker_it_can_read(
    global_broker, monkeypatch, broker
):
    global_broker(broker)
    monkeypatch.setenv("REDIS_URL", "redis://user:secret@env-host:6379/2")
    for key in ("AMQP_URL", "RABBITMQ_URL", "RABBITMQ_BIGWIG_URL", "CLOUDAMQP_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("REDIS_TLS_URL", raising=False)

    assert dramatiq_macro.plan_connection_options() == {}
    assert dramatiq_macro.plan_source() == "redis://***@env-host:6379/2"


def test_a_plan_sample_counts_the_queue_of_the_app_broker(global_broker, monkeypatch):
    broker = global_broker(RedisBroker(url=redis_url, namespace="appns"))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    try:
        broker.client.delete("appns:orders", "appns:orders.msgs")
        broker.declare_queue("orders")
        broker.enqueue(
            Message(
                queue_name="orders", actor_name="work", args=(), kwargs={}, options={}
            )
        )

        sample_plan(
            {
                "name": "worker",
                "adapter": "dramatiq",
                "strategy": "jqs",
                "queues": ["orders"],
            }
        )

        assert list(
            HireFire.configuration.buffer.flush()["worker"]["jqs"].values()
        ) == [1]
    finally:
        broker.client.delete("appns:orders", "appns:orders.msgs")
        broker.close()


def test_sample_pika_parameters_set_lease_safe_timeouts():
    parameters = dramatiq_macro._sample_pika_parameters(
        url="amqp://guest:guest@127.0.0.1:5672/"
    )
    assert parameters.socket_timeout == _SAMPLE_AMQP_TIMEOUT
    assert parameters.stack_timeout == _SAMPLE_AMQP_TIMEOUT
    assert parameters.blocked_connection_timeout == _SAMPLE_AMQP_TIMEOUT
    assert parameters.connection_attempts == 1
    assert parameters.retry_delay == 0


def test_injected_broker_parameters_are_copied_not_mutated(monkeypatch):
    original = pika.URLParameters("amqp://guest:guest@127.0.0.1:1/")
    original.socket_timeout = 99
    original.stack_timeout = 99
    original.blocked_connection_timeout = 99
    original.connection_attempts = 4
    original.retry_delay = 2
    captured: dict[str, object] = {}

    broker = SimpleNamespace(parameters=original)
    monkeypatch.setattr(dramatiq_macro, "_is_rabbitmq_broker", lambda _broker: True)

    def fake_blocking(parameters=None):
        captured["socket_timeout"] = parameters.socket_timeout
        captured["stack_timeout"] = parameters.stack_timeout
        captured["blocked_connection_timeout"] = parameters.blocked_connection_timeout
        captured["connection_attempts"] = parameters.connection_attempts
        captured["retry_delay"] = parameters.retry_delay
        raise OSError("stop after params")

    monkeypatch.setattr(pika, "BlockingConnection", fake_blocking)

    with pytest.raises(OSError, match="stop after params"):
        job_queue_size("default", broker=broker)
    assert original.socket_timeout == 99
    assert original.stack_timeout == 99
    assert original.blocked_connection_timeout == 99
    assert original.connection_attempts == 4
    assert original.retry_delay == 2
    assert captured["socket_timeout"] == _SAMPLE_AMQP_TIMEOUT
    assert captured["stack_timeout"] == _SAMPLE_AMQP_TIMEOUT
    assert captured["blocked_connection_timeout"] == _SAMPLE_AMQP_TIMEOUT
    assert captured["connection_attempts"] == 1
    assert captured["retry_delay"] == 0


def test_sample_pika_parameters_copies_each_host_in_a_list():
    first = pika.URLParameters("amqp://guest:guest@127.0.0.1:5672/")
    second = pika.URLParameters("amqp://guest:guest@127.0.0.1:5673/")
    first.socket_timeout = 99
    second.socket_timeout = 88
    source = [first, second]

    copied = dramatiq_macro._sample_pika_parameters(source=source)

    assert isinstance(copied, list)
    assert len(copied) == 2
    assert copied[0] is not first
    assert copied[1] is not second
    assert copied[0].socket_timeout == _SAMPLE_AMQP_TIMEOUT
    assert copied[1].socket_timeout == _SAMPLE_AMQP_TIMEOUT
    assert copied[0].stack_timeout == _SAMPLE_AMQP_TIMEOUT
    assert copied[1].blocked_connection_timeout == _SAMPLE_AMQP_TIMEOUT
    assert copied[0].connection_attempts == 1
    assert copied[1].retry_delay == 0
    assert first.socket_timeout == 99
    assert second.socket_timeout == 88


def test_owned_amqp_size_times_out_on_blackhole(monkeypatch):
    monkeypatch.setattr(dramatiq_macro, "_SAMPLE_AMQP_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"amqp://guest:guest@127.0.0.1:{port}//"
        assert_sample_bounded(
            lambda: job_queue_size("default", broker_url=url),
            AMQPConnectorStackTimeout,
        )


def test_owned_amqp_size_without_blocking_connection_times_out_on_blackhole(
    monkeypatch,
):
    monkeypatch.setattr(dramatiq_macro, "_SAMPLE_AMQP_TIMEOUT", 0.3)
    monkeypatch.delattr(dramatiq_macro.pika, "BlockingConnection")
    with blackhole_server() as port:
        url = f"amqp://guest:guest@127.0.0.1:{port}//"
        assert_sample_bounded(
            lambda: job_queue_size("default", broker_url=url),
            TimeoutError,
        )


def test_without_blocking_connection_the_next_host_of_a_list_is_tried(monkeypatch):
    monkeypatch.setattr(dramatiq_macro, "_SAMPLE_AMQP_TIMEOUT", 0.3)
    monkeypatch.delattr(dramatiq_macro.pika, "BlockingConnection")
    with blackhole_server() as port:
        hosts = [
            pika.URLParameters(f"amqp://guest:guest@127.0.0.1:{port}//"),
            pika.URLParameters(
                f"amqp://guest:guest@127.0.0.1:{os.environ.get('RABBITMQ_PORT', '5672')}"
            ),
        ]
        broker = type(
            "RabbitmqBroker",
            (),
            {"__module__": "dramatiq.brokers.rabbitmq", "parameters": hosts},
        )

        assert job_queue_size("hf_no_such_queue_for_failover", broker=broker()) == 0


def test_owned_amqp_latency_times_out_on_blackhole(monkeypatch):
    monkeypatch.setattr(dramatiq_macro, "_SAMPLE_AMQP_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"amqp://guest:guest@127.0.0.1:{port}//"
        assert_sample_bounded(
            lambda: job_queue_latency("default", broker_url=url),
            AMQPConnectorStackTimeout,
        )


def test_plan_drops_sample_when_dramatiq_amqp_handshake_times_out(monkeypatch, caplog):
    monkeypatch.setattr(dramatiq_macro, "_SAMPLE_AMQP_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"amqp://user:secret@127.0.0.1:{port}//"
        monkeypatch.setenv("HIREFIRE_DRAMATIQ_URL", url)
        with patch.object(plan, "load_macro", return_value=dramatiq_macro):
            sample_plan(
                {
                    "name": "worker",
                    "adapter": "dramatiq",
                    "strategy": "jqs",
                    "queues": ["default"],
                }
            )

    data = HireFire.configuration.buffer.flush()
    assert data.get("worker", {}).get("jqs") is None
    assert "raised" in caplog.text
    assert "amqp://***@127.0.0.1:" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize("value", [True, False])
def test_milliseconds_rejects_booleans(value):
    assert dramatiq_macro._milliseconds(value) is None
    assert dramatiq_macro._message_eta_ms({"options": {"eta": value}}) is None
    assert dramatiq_macro._message_enqueued_ms({"message_timestamp": value}) is None


@pytest.mark.parametrize("body", ["\ud800", 12345])
def test_decode_message_returns_none_for_unencodable_body(body):
    assert dramatiq_macro._decode_message(body) is None


@pytest.mark.parametrize(
    ("url", "leaked", "expected"),
    [
        ("redis://:pa/ss@host", ("pa", "ss"), "Invalid Redis URL: redis://***@host"),
        (
            "default:secret@host:5672",
            ("secret",),
            "Invalid Redis URL: ***@host:5672",
        ),
        ("amqp://:pa/ss@host", ("pa", "ss"), "Invalid AMQP URL: amqp://***@host"),
        (
            "amqps://user:secret@host:notport/vhost",
            ("secret",),
            "Invalid AMQP URL: amqps://***@host:notport/vhost",
        ),
    ],
)
def test_invalid_broker_url_does_not_leak_credentials(url, leaked, expected):
    with pytest.raises(ValueError) as failure:
        dramatiq_macro._connection_of_url(url, None)
    assert str(failure.value) == expected
    assert failure.value.__cause__ is None
    assert failure.value.__suppress_context__ is True
    for part in leaked:
        assert part not in str(failure.value)
