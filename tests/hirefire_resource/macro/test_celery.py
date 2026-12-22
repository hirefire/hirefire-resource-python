import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import redis
from amqp.exceptions import AccessRefused, NotFound, ResourceLocked
from celery import Celery, _state, current_app
from kombu import Queue, pools
from kombu.exceptions import OperationalError

from hirefire_resource import HireFire, plan
from hirefire_resource.errors import (
    MissingQueueError,
    SampleIncompleteError,
    SampleNotReadyError,
)
from hirefire_resource.macro import celery as celery_macro
from hirefire_resource.macro.celery import (
    _SAMPLE_BROKER_TIMEOUT,
    ChannelError,
    _job_queue_latency_rabbitmq,
    _job_queue_size_rabbitmq,
    _owned_celery_app,
    _redis_list_latency,
    _resolve_broker_url,
    async_job_queue_latency,
    async_job_queue_size,
    async_job_queue_working,
    job_queue_latency,
    job_queue_size,
    job_queue_working,
    run_at_header_signal,
)
from hirefire_resource.plan import hooks
from tests.helpers import (
    assert_float_seconds,
    assert_integer_count,
    assert_sample_bounded,
    blackhole_server,
    missing_public_names,
    sample_plan,
    threads_named,
    wait_until,
)

redis_url = f"redis://127.0.0.1:{os.environ.get('REDIS_PORT', '6379')}/0"
amqp_url = f"amqp://guest:guest@127.0.0.1:{os.environ.get('RABBITMQ_PORT', '5672')}"
broker_urls = [redis_url, amqp_url]

_SIZE_WAIT_S = 2.0
_SIZE_POLL_S = 0.02
_HELD_THREAD = "hirefire-celery-held-tasks"


def _celery(broker_url):
    app = Celery(broker=broker_url)
    app.conf.broker_pool_limit = None
    if str(broker_url).startswith("amqp"):
        app.conf.broker_transport_options = {"confirm_publish": True}
    return app


def _assert_latency(latency, age, since):
    waited = (datetime.now(UTC) - since).total_seconds()
    assert_float_seconds(latency)
    assert age - 1 <= latency <= age + waited + 1


def _assert_size(expected, *queues, **kwargs):
    deadline = time.monotonic() + _SIZE_WAIT_S
    seen = None
    while time.monotonic() < deadline:
        try:
            seen = job_queue_size(*queues, **kwargs)
        except SampleIncompleteError as error:
            seen = error
        else:
            assert_integer_count(seen)
            if seen == expected:
                return
        time.sleep(_SIZE_POLL_S)
    assert seen == expected


async def _assert_async_size(expected, *queues, **kwargs):
    deadline = time.monotonic() + _SIZE_WAIT_S
    seen = None
    while time.monotonic() < deadline:
        try:
            seen = await async_job_queue_size(*queues, **kwargs)
        except SampleIncompleteError as error:
            seen = error
        else:
            assert_integer_count(seen)
            if seen == expected:
                return
        await asyncio.sleep(_SIZE_POLL_S)
    assert seen == expected


@pytest.fixture(scope="session", params=broker_urls)
def _session_celery_app(request):
    return _celery(request.param)


@pytest.fixture
def celery_app(_session_celery_app):
    broker_url = _session_celery_app.conf.broker_url

    if broker_url.startswith("redis://"):
        with _session_celery_app.connection_or_acquire() as connection:
            connection.default_channel.client.flushdb()

    elif broker_url.startswith("amqp://"):
        with _session_celery_app.connection_or_acquire() as connection:
            channel = connection.default_channel
            for queue in ["celery", "mailer"]:
                channel.queue_delete(queue=queue)
                channel.queue_declare(queue=queue, durable=True, auto_delete=False)

    return _session_celery_app


@pytest.fixture(autouse=True)
def fast_held_tasks(monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_TIMEOUT", 0.05)
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_REFRESH_INTERVAL", 0.05)
    yield
    celery_macro.reinit_after_fork()
    for thread in threads_named(_HELD_THREAD):
        thread.join(10)
    assert threads_named(_HELD_THREAD) == []


def test_library_loaded_is_true_when_celery_package_is_imported():
    assert plan.load_macro("celery") is not None
    assert plan.any_library_loaded()


def test_plan_does_not_import_celery_when_host_is_unloaded():
    removed = {}
    keys = [
        k
        for k in list(sys.modules)
        if k == "celery"
        or k.startswith("celery.")
        or k == "hirefire_resource.macro.celery"
    ]
    for key in keys:
        removed[key] = sys.modules.pop(key)
    try:
        assert plan.load_macro("celery") is None
        with plan.around_job_queue_sample(HireFire.configuration.logger):
            pass
        plan.reinit_macros_after_fork(HireFire.configuration.logger)
        assert "celery" not in sys.modules
        assert "hirefire_resource.macro.celery" not in sys.modules
    finally:
        sys.modules.update(removed)


def test_job_queue_latency_missing_queue():
    with pytest.raises(MissingQueueError):
        job_queue_latency()


def test_job_queue_latency_without_jobs(celery_app):
    latency = job_queue_latency("celery", broker_url=celery_app.conf.broker_url)
    assert_float_seconds(latency)
    assert latency == 0


def enqueue_for_job_queue_latency_with_job(celery_app):
    now = datetime.now(UTC)

    for i in reversed(range(5)):
        celery_app.send_task(
            "test_task", queue="celery", eta=(now - timedelta(seconds=i))
        )
        celery_app.send_task(
            "test_task", queue="mailer", eta=(now - timedelta(seconds=i * 2))
        )
    return now


def test_job_queue_latency_with_jobs(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(
        job_queue_latency("celery", broker_url=celery_app.conf.broker_url),
        4,
        enqueued_at,
    )
    _assert_latency(
        job_queue_latency("mailer", broker_url=celery_app.conf.broker_url),
        8,
        enqueued_at,
    )
    _assert_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


BOOT_THEN_PUBLISH = """
import sys
from datetime import datetime, timedelta, timezone
from celery import Celery
from hirefire_resource import HireFire

HireFire.boot()
app = Celery(broker=sys.argv[1])
eta = datetime.now(timezone.utc) - timedelta(seconds=30)
app.send_task("test_task", queue="celery", eta=eta)
HireFire.configuration.stop_dispatcher(flush=False)
"""

BOOT_BEFORE_CELERY_THEN_PUBLISH = """
import sys
import time
from datetime import datetime, timedelta, timezone
from hirefire_resource import HireFire

HireFire.boot()
from celery import Celery

app = Celery(broker=sys.argv[1])
for _ in range(200):
    macro = sys.modules.get("hirefire_resource.macro.celery")
    if getattr(macro, "plan_connection_options", None) is not None:
        break
    time.sleep(0.05)
eta = datetime.now(timezone.utc) - timedelta(seconds=30)
app.send_task("test_task", queue="celery", eta=eta)
HireFire.configuration.stop_dispatcher(flush=False)
"""


def _publish_from_another_process(script, broker_url, dyno):
    published_at = datetime.now(UTC)
    subprocess.run(
        [sys.executable, "-c", script, broker_url],
        env={
            **os.environ,
            "HIREFIRE_TOKEN": "test-token",
            "HIREFIRE_DATA_URL": "http://127.0.0.1:9",
            "DYNO": dyno,
        },
        check=True,
        capture_output=True,
        timeout=60,
    )
    return published_at


def test_a_process_that_boots_with_celery_loaded_writes_the_time_a_task_is_due(
    celery_app,
):
    broker_url = celery_app.conf.broker_url

    published_at = _publish_from_another_process(BOOT_THEN_PUBLISH, broker_url, "web.1")

    _assert_latency(
        job_queue_latency("celery", broker_url=broker_url), 30, published_at
    )


def test_a_process_that_loads_celery_after_its_boot_writes_the_time_a_task_is_due(
    celery_app,
):
    broker_url = celery_app.conf.broker_url

    published_at = _publish_from_another_process(
        BOOT_BEFORE_CELERY_THEN_PUBLISH, broker_url, "worker.1"
    )

    _assert_latency(
        job_queue_latency("celery", broker_url=broker_url), 30, published_at
    )


def test_a_task_published_with_protocol_one_carries_the_time_it_is_due(celery_app):
    broker_url = celery_app.conf.broker_url
    app = _celery(broker_url)
    app.conf.task_protocol = 1
    published_at = datetime.now(UTC)

    app.send_task("test_task", queue="celery", eta=published_at - timedelta(seconds=30))

    _assert_latency(
        job_queue_latency("celery", broker_url=broker_url), 30, published_at
    )


def test_the_publish_handler_writes_into_an_empty_header_mapping():
    headers = {}

    celery_macro.run_at_header_signal(headers=headers, body={"eta": None})

    assert datetime.fromisoformat(headers["run_at"]).tzinfo is not None


def test_the_publish_handler_does_nothing_for_a_publish_without_headers():
    assert celery_macro.run_at_header_signal(headers=None, body={"eta": None}) is None


def test_the_publish_handler_tolerates_unwritable_or_broken_headers():
    class BrokenHeaders:
        def get(self, _key):
            raise RuntimeError("boom")

    assert celery_macro.run_at_header_signal(headers=BrokenHeaders()) is None
    assert celery_macro.run_at_header_signal(headers=object()) is None


def test_the_publish_handler_takes_the_time_from_the_body_of_a_protocol_one_task():
    headers = {}

    celery_macro.run_at_header_signal(
        headers=headers, body={"eta": "2026-01-01T00:00:00+00:00"}
    )

    assert headers == {"run_at": "2026-01-01T00:00:00+00:00"}


def test_job_queue_latency_with_jobs_multi(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(
        job_queue_latency("celery", "mailer", broker_url=celery_app.conf.broker_url),
        8,
        enqueued_at,
    )
    _assert_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


@pytest.mark.asyncio
async def test_async_job_queue_latency_missing_queue():
    with pytest.raises(MissingQueueError):
        await async_job_queue_latency()


@pytest.mark.asyncio
async def test_job_queue_latency_without_jobs_async(celery_app):
    latency = await async_job_queue_latency(
        "celery", broker_url=celery_app.conf.broker_url
    )
    assert_float_seconds(latency)
    assert latency == 0


@pytest.mark.asyncio
async def test_job_queue_latency_with_jobs_async(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(
        await async_job_queue_latency("celery", broker_url=celery_app.conf.broker_url),
        4,
        enqueued_at,
    )
    _assert_latency(
        await async_job_queue_latency("mailer", broker_url=celery_app.conf.broker_url),
        8,
        enqueued_at,
    )
    await _assert_async_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


@pytest.mark.asyncio
async def test_job_queue_latency_with_jobs_multi_async(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(
        await async_job_queue_latency(
            "celery", "mailer", broker_url=celery_app.conf.broker_url
        ),
        8,
        enqueued_at,
    )
    await _assert_async_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


def test_job_queue_size_missing_queue():
    with pytest.raises(MissingQueueError):
        job_queue_size()


def test_job_queue_size_without_jobs(celery_app):
    size = job_queue_size(
        "celery", broker_url=celery_app.conf.broker_url, skip_working=True
    )
    assert_integer_count(size)
    assert size == 0


def test_job_queue_size_with_jobs(celery_app):
    for _ in range(5):
        celery_app.send_task("test_task", queue="celery")
        celery_app.send_task("test_task", queue="mailer")

    _assert_size(5, "celery", broker_url=celery_app.conf.broker_url, skip_working=True)
    _assert_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


def test_job_queue_size_dedupes_and_trims_queue_names(celery_app):
    for _ in range(3):
        celery_app.send_task("test_task", queue="celery")

    _assert_size(
        3,
        "celery",
        " celery ",
        "celery",
        broker_url=celery_app.conf.broker_url,
        skip_working=True,
    )


def test_job_queue_size_blank_queue_names_raise():
    with pytest.raises(MissingQueueError):
        job_queue_size("  ", "")


def test_plan_drops_sample_when_celery_raises_operational_error(monkeypatch, caplog):
    @contextmanager
    def boom(*_args, **_kwargs):
        raise OperationalError("broker down")
        yield None

    monkeypatch.setattr(celery_macro, "_sample_connection", boom)
    with patch.object(plan, "load_macro", return_value=celery_macro):
        sample_plan(
            {
                "name": "worker",
                "adapter": "celery",
                "strategy": "jqs",
                "queues": ["celery"],
            }
        )

    data = HireFire.configuration.buffer.flush()
    assert data.get("worker", {}).get("jqs") is None
    assert "OperationalError" in caplog.text
    assert "broker down" in caplog.text


def test_job_queue_size_reraises_operational_error(monkeypatch):
    @contextmanager
    def boom():
        raise OperationalError("broker down")
        yield None

    monkeypatch.setattr(
        "hirefire_resource.macro.celery._sample_connection",
        lambda _app, _url: boom(),
    )
    with pytest.raises(OperationalError, match="broker down"):
        job_queue_size("celery", broker_url="redis://localhost:6379/0")
    assert celery_macro._held_tasks == {}


def test_job_queue_latency_reraises_operational_error(monkeypatch):
    @contextmanager
    def boom():
        raise OperationalError("broker down")
        yield None

    monkeypatch.setattr(
        "hirefire_resource.macro.celery._sample_connection",
        lambda _app, _url: boom(),
    )
    with pytest.raises(OperationalError, match="broker down"):
        job_queue_latency("celery", broker_url="redis://localhost:6379/0")


def test_mitigate_connection_reset_error_preserves_name_and_retries_once(
    monkeypatch,
):
    assert celery_macro.job_queue_size.__name__ == "job_queue_size"
    assert celery_macro.job_queue_latency.__name__ == "job_queue_latency"

    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))
    calls = [0]

    @celery_macro.mitigate_connection_reset_error()
    def flaky_function():
        calls[0] += 1
        if calls[0] == 1:
            raise ConnectionResetError("reset")
        return 7

    assert flaky_function() == 7
    assert calls[0] == 2
    assert slept == []


@pytest.mark.asyncio
async def test_async_job_queue_size_missing_queue():
    with pytest.raises(MissingQueueError):
        await async_job_queue_size()


@pytest.mark.asyncio
async def test_job_queue_size_without_jobs_async(celery_app):
    size = await async_job_queue_size(
        "celery", broker_url=celery_app.conf.broker_url, skip_working=True
    )
    assert_integer_count(size)
    assert size == 0


@pytest.mark.asyncio
async def test_job_queue_size_with_jobs_async(celery_app):
    for _ in range(5):
        celery_app.send_task("test_task", queue="celery")
        celery_app.send_task("test_task", queue="mailer")

    await _assert_async_size(
        5, "celery", broker_url=celery_app.conf.broker_url, skip_working=True
    )
    await _assert_async_size(
        10, "celery", "mailer", broker_url=celery_app.conf.broker_url, skip_working=True
    )


@pytest.fixture
def quorum_queue():
    name = f"hf_celery_quorum_{uuid.uuid4().hex[:8]}"
    arguments = {"x-queue-type": "quorum"}
    app = _celery(amqp_url)
    app.conf.task_queues = [Queue(name, queue_arguments=arguments)]
    with app.connection_or_acquire() as connection:
        connection.default_channel.queue_declare(
            queue=name, durable=True, auto_delete=False, arguments=arguments
        )

    yield app, name

    with app.connection_or_acquire() as connection:
        connection.default_channel.queue_delete(queue=name)


def test_latency_samples_leave_the_head_message_of_a_quorum_queue_in_the_queue(
    quorum_queue,
):
    app, name = quorum_queue
    app.send_task("test_task", queue=name)
    _assert_size(1, name, celery_app=app, skip_working=True)

    for _ in range(25):
        assert job_queue_latency(name, broker_url=amqp_url) >= 0

    _assert_size(1, name, celery_app=app, skip_working=True)


@pytest.fixture
def priority_celery_app():
    app = _celery(amqp_url)

    queue_arguments = {"x-max-priority": 10}
    app.conf.task_queues = [
        Queue("priority_queue", queue_arguments=queue_arguments),
    ]
    app.conf.task_queue_max_priority = 10
    app.conf.task_default_priority = 5

    return app


@pytest.fixture
def setup_priority_queue(priority_celery_app):
    with priority_celery_app.connection_or_acquire() as connection:
        channel = connection.default_channel
        channel.queue_delete(queue="priority_queue")
        channel.queue_declare(
            queue="priority_queue",
            durable=True,
            auto_delete=False,
            arguments={"x-max-priority": 10},
        )

    yield priority_celery_app

    with priority_celery_app.connection_or_acquire() as connection:
        channel = connection.default_channel
        channel.queue_delete(queue="priority_queue")


def test_job_queue_size_reconnects_a_pooled_connection_that_kombu_closed(celery_app):
    app = _celery(celery_app.conf.broker_url)
    app.conf.broker_pool_limit = 2
    celery_app.send_task("test_task", queue="celery")
    previous = pools.get_limit()

    try:
        with pytest.raises(RuntimeError):
            with app.connection_or_acquire() as connection:
                _ = connection.default_channel
                raise RuntimeError("raised inside the block")

        _assert_size(1, "celery", celery_app=app, skip_working=True)
    finally:
        pools.set_limit(previous)


def test_job_queue_size_priority_queue_with_broker_url(setup_priority_queue):
    priority_celery_app = setup_priority_queue
    broker_url = priority_celery_app.conf.broker_url

    priority_celery_app.send_task("test_task", queue="priority_queue")
    priority_celery_app.send_task("test_task", queue="priority_queue")

    _assert_size(2, "priority_queue", broker_url=broker_url, skip_working=True)


def test_job_queue_size_priority_queue_with_celery_app_returns_correct_count(
    setup_priority_queue,
):
    priority_celery_app = setup_priority_queue

    priority_celery_app.send_task("test_task", queue="priority_queue")
    priority_celery_app.send_task("test_task", queue="priority_queue")
    priority_celery_app.send_task("test_task", queue="priority_queue")

    _assert_size(3, "priority_queue", celery_app=priority_celery_app, skip_working=True)


def test_job_queue_size_raises_error_when_both_broker_url_and_celery_app_provided(
    setup_priority_queue,
):
    priority_celery_app = setup_priority_queue

    with pytest.raises(ValueError) as exc_info:
        job_queue_size(
            "priority_queue",
            broker_url=amqp_url,
            celery_app=priority_celery_app,
        )

    assert "Cannot specify both" in str(exc_info.value)


@pytest.mark.asyncio
async def test_async_job_queue_size_raises_error_when_both_broker_url_and_celery_app_provided(
    setup_priority_queue,
):
    priority_celery_app = setup_priority_queue

    with pytest.raises(ValueError) as exc_info:
        await async_job_queue_size(
            "priority_queue",
            broker_url=amqp_url,
            celery_app=priority_celery_app,
        )

    assert "Cannot specify both" in str(exc_info.value)


def test_tasks_sent_with_a_priority_count_in_the_size_and_the_latency(celery_app):
    broker_url = celery_app.conf.broker_url
    sent_at = datetime.now(UTC)
    celery_app.send_task(
        "test_task", queue="celery", priority=3, eta=sent_at - timedelta(seconds=8)
    )
    celery_app.send_task(
        "test_task", queue="celery", eta=sent_at - timedelta(seconds=2)
    )
    celery_app.send_task(
        "test_task", queue="celery", priority=9, eta=sent_at - timedelta(seconds=5)
    )

    _assert_size(3, "celery", broker_url=broker_url, skip_working=True)
    _assert_latency(job_queue_latency("celery", broker_url=broker_url), 8, sent_at)


def test_redis_reads_the_priority_steps_of_the_app_it_samples(celery_app):
    if not celery_app.conf.broker_url.startswith("redis://"):
        pytest.skip("Priority steps are a setting of the Redis transport")
    app = _celery(redis_url)
    app.conf.broker_transport_options = {"priority_steps": list(range(10))}
    sent_at = datetime.now(UTC)
    app.send_task(
        "test_task", queue="celery", priority=4, eta=sent_at - timedelta(seconds=6)
    )

    _assert_size(1, "celery", celery_app=app, skip_working=True)
    _assert_latency(job_queue_latency("celery", celery_app=app), 6, sent_at)


def test_job_queue_size_with_mismatched_priority_arguments(celery_app):
    broker_url = celery_app.conf.broker_url

    if not broker_url.startswith("amqp"):
        pytest.skip("Priority queues only work with RabbitMQ")

    queue_name = f"test_mismatch_{uuid.uuid4().hex[:8]}"

    temp_app = _celery(broker_url)
    temp_app.conf.task_queues = [
        Queue(queue_name, queue_arguments={"x-max-priority": 20}),
    ]

    try:
        with temp_app.connection_or_acquire() as connection:
            channel = connection.default_channel
            channel.queue_declare(
                queue=queue_name,
                durable=True,
                auto_delete=False,
                arguments={"x-max-priority": 20},
            )

        temp_app.send_task("test_task", queue=queue_name)
        temp_app.send_task("test_task", queue=queue_name)

        wrong_app = Celery(broker=broker_url)
        wrong_app.conf.task_queues = [
            Queue(queue_name, queue_arguments={"x-max-priority": 10}),
        ]

        _assert_size(2, queue_name, celery_app=wrong_app, skip_working=True)

        correct_app = Celery(broker=broker_url)
        correct_app.conf.task_queues = [
            Queue(queue_name, queue_arguments={"x-max-priority": 20}),
        ]

        _assert_size(2, queue_name, celery_app=correct_app, skip_working=True)

    finally:
        try:
            with temp_app.connection_or_acquire() as connection:
                channel = connection.default_channel
                channel.queue_delete(queue=queue_name)
        except Exception:
            pass


def test_job_queue_latency_redis_accepts_str_payload():
    now = datetime.now(UTC)
    run_at = (now - timedelta(seconds=5)).isoformat()
    payload = (
        '{"headers": {"run_at": "'
        + run_at
        + '"}, "body": "", "content-type": "application/json"}'
    )

    class FakeClient:
        def lrange(self, queue, start, end):
            return [payload][start : end + 1 or None]

    class FakeChannel:
        client = FakeClient()

    _assert_latency(_redis_list_latency(FakeChannel(), "celery"), 5, now)


def test_queue_arguments_are_read_for_the_sampled_queues_only():
    app = Celery(broker=redis_url)
    app.conf.task_queues = [
        Queue("sampled", queue_arguments={"x-max-priority": 5}),
        Queue("other", queue_arguments={"x-max-priority": 9}),
    ]

    arguments = celery_macro._get_queue_arguments_from_app(app, {"sampled"})

    assert arguments == {"sampled": {"x-max-priority": 5}}


def test_a_rabbitmq_task_that_no_client_stamped_reads_as_no_latency_and_goes_back():
    class Message:
        headers = {"task": "app.work"}
        delivery_tag = 7

    class FakeChannel:
        def __init__(self):
            self.messages = [Message()]
            self.sent = []

        def basic_get(self, queue):
            return self.messages.pop(0) if self.messages else None

        def send_method(self, method, format, arguments):
            self.sent.append((method, format, arguments))

    channel = FakeChannel()
    latency = _job_queue_latency_rabbitmq(channel, "celery")

    assert_float_seconds(latency)
    assert latency == 0
    assert channel.sent == [((60, 120), "Lbb", (7, False, True))]


def test_job_queue_latency_redis_corrupt_queue_does_not_hide_sibling():
    now = datetime.now(UTC)
    run_at = (now - timedelta(seconds=8)).isoformat()
    payload = '{"headers": {"run_at": "' + run_at + '"}}'

    class FakeClient:
        def lrange(self, queue, start, end):
            return ["not-json" if queue == "bad" else payload][start : end + 1 or None]

    class FakeChannel:
        client = FakeClient()

    channel = FakeChannel()
    bad = _redis_list_latency(channel, "bad")
    good = _redis_list_latency(channel, "good")
    assert_float_seconds(bad)
    assert bad == 0
    _assert_latency(good, 8, now)


def test_a_sample_leaves_the_current_app_of_its_thread_in_place():
    previous = current_app._get_current_object()
    host = Celery("host", broker=redis_url)
    try:
        assert current_app.main == "host"

        job_queue_size("celery", broker_url=redis_url, skip_working=True)
        job_queue_latency("celery", broker_url=redis_url)

        assert current_app.main == "host"
    finally:
        host.close()
        previous.set_current()


def test_job_queue_latency_rabbitmq_requeues_after_parse_error():
    class BrokenMessage:
        headers = object()
        delivery_tag = 7

    class FakeChannel:
        def __init__(self):
            self.messages = [BrokenMessage()]
            self.sent = []

        def basic_get(self, queue):
            return self.messages.pop(0) if self.messages else None

        def send_method(self, method, format, arguments):
            self.sent.append((method, format, arguments))

    channel = FakeChannel()
    latency = _job_queue_latency_rabbitmq(channel, "celery")
    assert_float_seconds(latency)
    assert latency == 0

    assert channel.sent == [((60, 120), "Lbb", (7, False, True))]


def test_job_queue_latency_redis_empty_queue_is_float_zero():
    class FakeClient:
        def lrange(self, queue, start, end):
            return []

    class FakeChannel:
        client = FakeClient()

    latency = _redis_list_latency(FakeChannel(), "celery")
    assert_float_seconds(latency)
    assert latency == 0


def test_job_queue_latency_redis_future_run_at_is_float_zero():
    run_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    payload = '{"headers": {"run_at": "' + run_at + '"}}'

    class FakeClient:
        def lrange(self, queue, start, end):
            return [payload][start : end + 1 or None]

    class FakeChannel:
        client = FakeClient()

    latency = _redis_list_latency(FakeChannel(), "celery")
    assert_float_seconds(latency)
    assert latency == 0


class _RedisList:
    def __init__(self, items):
        self.items = items
        self.reads = []

    def lrange(self, queue, start, end):
        self.reads.append((start, end))
        return self.items[start : end + 1 or None]


def _stamped(seconds):
    run_at = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()
    return '{"headers": {"run_at": "' + run_at + '"}}'


def test_the_redis_latency_reads_past_the_tasks_that_are_not_due(monkeypatch):
    monkeypatch.setattr(celery_macro, "_DUE_SCAN_CHUNK", 3)
    since = datetime.now(UTC)
    client = _RedisList([_stamped(-9)] + [_stamped(3600)] * 5)

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    _assert_latency(latency, 9, since)
    assert client.reads == [(-1, -1), (-4, -2), (-7, -5)]


def test_the_redis_latency_reads_a_due_head_alone():
    since = datetime.now(UTC)
    client = _RedisList([_stamped(3600), _stamped(-4)])

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    _assert_latency(latency, 4, since)
    assert client.reads == [(-1, -1)]


class _RabbitQueue:
    def __init__(self, *run_ats):
        self.messages = [
            SimpleNamespace(
                headers=(
                    {}
                    if run_at is None
                    else {
                        "run_at": (
                            run_at.isoformat()
                            if isinstance(run_at, datetime)
                            else run_at
                        )
                    }
                ),
                delivery_tag=tag + 1,
            )
            for tag, run_at in enumerate(run_ats)
        ]
        self.returned = []

    def basic_get(self, queue):
        return self.messages.pop(0) if self.messages else None

    def send_method(self, method, format, arguments):
        self.returned.append(arguments[0])


def test_the_rabbitmq_latency_peeks_past_the_tasks_that_are_not_due_and_returns_them():
    now = datetime.now(UTC)
    later = now + timedelta(hours=1)
    channel = _RabbitQueue(later, later, now - timedelta(seconds=7), now)

    latency = _job_queue_latency_rabbitmq(channel, "celery")

    _assert_latency(latency, 7, now)
    assert channel.returned == [1, 2, 3]


def test_the_redis_latency_reads_one_task_and_then_a_hundred_at_a_time_up_to_1001():
    client = _RedisList([_stamped(-9)] + [_stamped(3600)] * 1100)

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    assert_float_seconds(latency)
    assert latency == 0
    assert client.reads == [(-1, -1)] + [
        (-(seen + 100), -(seen + 1)) for seen in range(1, 1001, 100)
    ]


@pytest.mark.parametrize("tz", ["America/New_York", "Europe/Amsterdam"])
def test_due_latency_treats_naive_eta_as_utc(tz):
    now_dt = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
    naive_eta = (now_dt - timedelta(minutes=10)).replace(tzinfo=None).isoformat()
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = tz
    time.tzset()
    try:
        latency = celery_macro._due_latency(naive_eta, now_dt.timestamp())
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()

    assert latency == pytest.approx(600.0)


def test_sample_connection_does_not_leak_credentials_on_invalid_url():
    url = "redis://:pa/ss@host"
    app = _owned_celery_app(url)
    with pytest.raises(ValueError) as failure:
        celery_macro._sample_connection(app, url)
    assert str(failure.value) == "Invalid broker URL: redis://***@host"
    assert failure.value.__cause__ is None
    assert failure.value.__suppress_context__ is True
    assert "pa" not in str(failure.value)
    assert "ss" not in str(failure.value)


def test_the_rabbitmq_latency_peeks_at_ten_tasks_at_most():
    now = datetime.now(UTC)
    later = now + timedelta(hours=1)
    channel = _RabbitQueue(*[later] * 10, now - timedelta(seconds=7))

    latency = _job_queue_latency_rabbitmq(channel, "celery")

    assert_float_seconds(latency)
    assert latency == 0
    assert channel.returned == list(range(1, 11))


def test_a_task_without_a_due_time_is_skipped_in_favor_of_a_stamped_due_task():
    since = datetime.now(UTC)
    client = _RedisList([_stamped(-9), '{"headers": {}}'])

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    _assert_latency(latency, 9, since)
    assert client.reads == [(-1, -1), (-101, -2)]


def test_a_task_whose_due_time_cannot_be_read_is_skipped_in_favor_of_a_stamped_due_task():
    since = datetime.now(UTC)
    client = _RedisList([_stamped(-9), '{"headers": {"run_at": "not a time"}}'])

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    _assert_latency(latency, 9, since)
    assert client.reads == [(-1, -1), (-101, -2)]


def test_a_redis_queue_with_only_unstamped_or_unparseable_tasks_reads_zero():
    client = _RedisList(['{"headers": {"run_at": "not a time"}}', '{"headers": {}}'])

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    assert_float_seconds(latency)
    assert latency == 0


def test_rabbitmq_latency_skips_unstamped_and_unparseable_tasks_and_returns_them():
    now = datetime.now(UTC)
    channel = _RabbitQueue(None, "not a time", now - timedelta(seconds=8))

    latency = _job_queue_latency_rabbitmq(channel, "celery")

    _assert_latency(latency, 8, now)
    assert channel.returned == [1, 2, 3]


def test_rabbitmq_queue_with_only_unstamped_tasks_reads_zero_and_returns_them():
    channel = _RabbitQueue(None, "not a time")

    latency = _job_queue_latency_rabbitmq(channel, "celery")

    assert_float_seconds(latency)
    assert latency == 0
    assert channel.returned == [1, 2]


def test_a_task_due_in_this_very_second_counts_as_due(monkeypatch):
    monkeypatch.setattr(celery_macro, "time", SimpleNamespace(time=lambda: 1000.0))
    client = _RedisList(
        [
            '{"headers": {"run_at": "1970-01-01T00:16:30+00:00"}}',
            '{"headers": {"run_at": "1970-01-01T00:16:40+00:00"}}',
        ]
    )

    latency = _redis_list_latency(SimpleNamespace(client=client), "celery")

    assert latency == 0
    assert client.reads == [(-1, -1)]


def test_a_due_task_behind_a_task_with_a_future_eta_has_its_latency(celery_app):
    broker_url = celery_app.conf.broker_url
    sent_at = datetime.now(UTC)
    celery_app.send_task("test_task", queue="celery", eta=sent_at + timedelta(hours=1))
    celery_app.send_task(
        "test_task", queue="celery", eta=sent_at - timedelta(seconds=6)
    )

    _assert_latency(job_queue_latency("celery", broker_url=broker_url), 6, sent_at)
    _assert_latency(job_queue_latency("celery", broker_url=broker_url), 6, sent_at)
    _assert_size(2, "celery", broker_url=broker_url, skip_working=True)


def test_job_queue_latency_rabbitmq_empty_queue_is_float_zero():
    class FakeChannel:
        def basic_get(self, queue):
            return None

    latency = _job_queue_latency_rabbitmq(FakeChannel(), "celery")
    assert_float_seconds(latency)
    assert latency == 0


def channel_that_raises(error):
    class FakeChannel:
        def basic_get(self, queue):
            raise error

        def queue_declare(self, **options):
            raise error

    return FakeChannel()


@pytest.mark.parametrize(
    "error",
    [
        NotFound("NOT_FOUND - no queue 'celery' in vhost '/'"),
        ChannelError(
            "NOT_FOUND - no queue 'celery' in vhost '/'", (50, 10), reply_code=404
        ),
    ],
)
def test_a_rabbitmq_queue_that_does_not_exist_counts_as_empty(error):
    latency = _job_queue_latency_rabbitmq(channel_that_raises(error), "celery")

    assert_float_seconds(latency)
    assert latency == 0
    assert _job_queue_size_rabbitmq(channel_that_raises(error), "celery") == 0


def test_a_rabbitmq_queue_that_does_not_exist_is_named_once_in_the_log(caplog):
    error = NotFound("NOT_FOUND - no queue 'celery' in vhost '/'")

    queue = f"missing-{uuid.uuid4().hex}"

    _job_queue_size_rabbitmq(channel_that_raises(error), queue)
    _job_queue_latency_rabbitmq(channel_that_raises(error), queue)

    lines = [
        r.getMessage() for r in caplog.records if "does not exist" in r.getMessage()
    ]
    assert lines == [
        f'[HireFire] RabbitMQ queue "{queue}" does not exist. It counts as 0 messages.'
    ]


@pytest.mark.parametrize(
    "error",
    [
        AccessRefused("ACCESS_REFUSED"),
        NotFound(
            "NOT_FOUND - home node 'rabbit@b' of durable queue 'celery' in vhost '/' is down or inaccessible"
        ),
        ChannelError(
            "NOT_FOUND - home node 'rabbit@b' of durable queue 'celery' in vhost '/' is down or inaccessible",
            (50, 10),
            reply_code=404,
        ),
        ResourceLocked("RESOURCE_LOCKED"),
        ChannelError("PRECONDITION_FAILED", (60, 70), reply_code=406),
        ChannelError("channel closed"),
    ],
)
def test_another_channel_error_of_rabbitmq_fails_the_sample(error):
    with pytest.raises(ChannelError) as size:
        _job_queue_size_rabbitmq(channel_that_raises(error), "celery")
    with pytest.raises(ChannelError) as latency:
        _job_queue_latency_rabbitmq(channel_that_raises(error), "celery")

    assert size.value is error
    assert latency.value is error


def test_a_peeked_message_that_cannot_be_returned_fails_the_sample():
    error = ChannelError("PRECONDITION_FAILED", (60, 120), reply_code=406)

    class FakeChannel:
        def basic_get(self, queue):
            return SimpleNamespace(headers={}, delivery_tag=7)

        def send_method(self, *arguments):
            raise error

    with pytest.raises(ChannelError) as raised:
        _job_queue_latency_rabbitmq(FakeChannel(), "celery")

    assert raised.value is error


@pytest.mark.parametrize("missing_first", [True, False])
def test_rabbitmq_multi_queue_reads_existing_queue_alongside_missing_queue(
    monkeypatch, caplog, missing_first
):
    app = _celery(amqp_url)
    missing = f"missing-{uuid.uuid4().hex}"
    existing = f"existing-{uuid.uuid4().hex}"
    with app.connection_or_acquire() as connection:
        channel = connection.default_channel
        channel.queue_delete(queue=missing)
        channel.queue_delete(queue=existing)
        channel.queue_declare(queue=existing, durable=True, auto_delete=False)
    try:
        sent_at = datetime.now(UTC)
        for _ in range(2):
            app.send_task(
                "test_task",
                queue=existing,
                eta=sent_at - timedelta(seconds=6),
            )
        order = (missing, existing) if missing_first else (existing, missing)
        monkeypatch.setattr(
            celery_macro,
            "normalize_queues",
            lambda *_queues, allow_empty=False: order,
        )

        _assert_size(2, missing, existing, broker_url=amqp_url, skip_working=True)
        _assert_latency(
            job_queue_latency(missing, existing, broker_url=amqp_url), 6, sent_at
        )
        warnings = [
            record.getMessage()
            for record in caplog.records
            if "does not exist" in record.getMessage()
        ]
        assert warnings == [
            f'[HireFire] RabbitMQ queue "{missing}" does not exist. '
            "It counts as 0 messages."
        ]
    finally:
        with app.connection_or_acquire() as connection:
            connection.default_channel.queue_delete(queue=existing)


def test_rabbitmq_multi_queue_reopens_a_closed_channel_after_missing_queue(monkeypatch):
    due = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    opened = []
    closed = []

    class ClosingChannel:
        def __init__(self, index):
            self.index = index
            self.is_open = True

        def queue_declare(self, queue, passive=True, arguments=None):
            assert self.is_open
            if queue == "missing":
                self.is_open = False
                raise NotFound("NOT_FOUND - no queue 'missing' in vhost '/'")
            return SimpleNamespace(message_count=3)

        def basic_get(self, queue):
            assert self.is_open
            if queue == "missing":
                self.is_open = False
                raise NotFound("NOT_FOUND - no queue 'missing' in vhost '/'")
            return SimpleNamespace(delivery_tag=1, headers={"run_at": due})

        def send_method(self, _method, _sig, _args):
            assert self.is_open

        def close(self):
            closed.append(self.index)
            if self.index == 0:
                raise RuntimeError("already closed")

    class FakeConnection:
        def channel(self):
            channel = ClosingChannel(len(opened))
            opened.append(channel)
            return channel

    @contextmanager
    def fake_connection(_app, _url, *, followed=False):
        yield FakeConnection()

    monkeypatch.setattr(celery_macro, "_connection", fake_connection)
    monkeypatch.setattr(
        celery_macro,
        "normalize_queues",
        lambda *_queues, allow_empty=False: ("missing", "existing"),
    )
    app = SimpleNamespace(conf=SimpleNamespace(task_queues=[]))

    assert job_queue_size("missing", "existing", celery_app=app, skip_working=True) == 3
    latency = job_queue_latency("missing", "existing", celery_app=app)

    assert_float_seconds(latency)
    assert latency >= 9.0
    assert len(opened) == 4
    assert closed == [0, 1, 2, 3]


def _held_tasks_control():
    active_task = {
        "delivery_info": {"routing_key": "celery"},
        "id": "active-1",
    }
    reserved_task = {
        "delivery_info": {"routing_key": "celery"},
        "id": "reserved-1",
    }
    mailer_task = {
        "delivery_info": {"routing_key": "mailer"},
        "id": "reserved-2",
    }

    class HeldTasksInspect:
        def active(self):
            return {"worker@host": [active_task, dict(active_task, id="active-2")]}

        def reserved(self):
            return {"worker@host": [reserved_task, mailer_task]}

    class TrackingControl:
        def __init__(self):
            self.inspect_calls = 0
            self.error = None
            self.mailbox = SimpleNamespace(unclaimed={})

        def inspect(self, *args, **kwargs):
            self.inspect_calls += 1
            if self.error is not None:
                raise self.error
            return HeldTasksInspect()

    return TrackingControl()


def test_job_queue_size_counts_the_tasks_workers_hold(celery_app, monkeypatch):
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="mailer")
    control = _held_tasks_control()
    monkeypatch.setattr(celery_app, "control", control)

    _assert_size(5, "celery", celery_app=celery_app)
    _assert_size(2, "mailer", celery_app=celery_app)
    _assert_size(7, "celery", "mailer", celery_app=celery_app)
    assert control.inspect_calls > 0
    assert len(threads_named(_HELD_THREAD)) == 1


def test_job_queue_size_without_broker_jobs_counts_the_tasks_workers_hold(
    celery_app, monkeypatch
):
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())

    _assert_size(3, "celery", celery_app=celery_app)
    _assert_size(0, "other", celery_app=celery_app)


def test_job_queue_size_drops_the_first_sample_after_a_start(celery_app, monkeypatch):
    celery_app.send_task("test_task", queue="celery")
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())

    with pytest.raises(SampleNotReadyError):
        job_queue_size("celery", celery_app=celery_app)

    _assert_size(4, "celery", celery_app=celery_app)


def test_job_queue_working_is_what_job_queue_size_adds(celery_app, monkeypatch):
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="mailer")
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())
    _assert_size(5, "celery", celery_app=celery_app)
    _assert_size(7, "celery", "mailer", celery_app=celery_app)

    for queues in (("celery",), ("mailer",), ("celery", "mailer")):
        working = job_queue_working(*queues, celery_app=celery_app)
        assert_integer_count(working)
        size = job_queue_size(*queues, celery_app=celery_app)
        waiting = job_queue_size(*queues, celery_app=celery_app, skip_working=True)
        assert working == size - waiting

    assert job_queue_working("celery", celery_app=celery_app) == 3
    assert job_queue_working("mailer", celery_app=celery_app) == 1
    assert len(threads_named(_HELD_THREAD)) == 1


def test_job_queue_working_starts_the_thread_and_drops_the_first_sample(
    celery_app, monkeypatch
):
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())

    with pytest.raises(SampleNotReadyError):
        job_queue_working("celery", celery_app=celery_app)
    assert len(threads_named(_HELD_THREAD)) == 1

    _assert_size(3, "celery", celery_app=celery_app)
    assert job_queue_working("celery", celery_app=celery_app) == 3
    assert len(threads_named(_HELD_THREAD)) == 1


def test_job_queue_working_by_broker_url_counts_nothing_when_no_worker_answers(
    celery_app,
):
    broker_url = celery_app.conf.broker_url

    with pytest.raises(SampleIncompleteError):
        job_queue_working("celery", broker_url=broker_url)

    _assert_size(0, "celery", broker_url=broker_url)
    assert job_queue_working("celery", broker_url=broker_url) == 0
    assert list(celery_macro._held_tasks) == [broker_url]


@pytest.mark.asyncio
async def test_async_job_queue_working_counts_the_tasks_workers_hold(
    celery_app, monkeypatch
):
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())
    await _assert_async_size(3, "celery", celery_app=celery_app)

    assert await async_job_queue_working("celery", celery_app=celery_app) == 3
    assert await async_job_queue_working("celery", "mailer", celery_app=celery_app) == 4


def test_job_queue_size_skip_working_never_asks_the_workers(celery_app, monkeypatch):
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="mailer")
    control = _held_tasks_control()
    monkeypatch.setattr(celery_app, "control", control)

    _assert_size(2, "celery", celery_app=celery_app, skip_working=True)
    _assert_size(3, "celery", "mailer", celery_app=celery_app, skip_working=True)
    _assert_size(2, "celery", broker_url=celery_app.conf.broker_url, skip_working=True)

    assert control.inspect_calls == 0
    assert celery_macro._held_tasks == {}
    assert threads_named(_HELD_THREAD) == []


def test_job_queue_size_skip_working_false_or_none_counts_held_tasks(
    celery_app, monkeypatch
):
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())

    _assert_size(3, "celery", celery_app=celery_app, skip_working=False)
    _assert_size(3, "celery", celery_app=celery_app, skip_working=None)


@pytest.mark.asyncio
async def test_async_job_queue_size_counts_held_tasks_unless_skipped(
    celery_app, monkeypatch
):
    celery_app.send_task("test_task", queue="celery")
    monkeypatch.setattr(celery_app, "control", _held_tasks_control())

    await _assert_async_size(1, "celery", celery_app=celery_app, skip_working=True)
    assert celery_macro._held_tasks == {}

    await _assert_async_size(4, "celery", celery_app=celery_app)


def test_job_queue_size_by_broker_url_counts_no_held_tasks_when_no_worker_answers(
    celery_app,
):
    broker_url = celery_app.conf.broker_url
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="celery")
    previous = pools.get_limit()
    pools.set_limit(7)

    try:
        with pytest.raises(SampleIncompleteError):
            job_queue_size("celery", broker_url=broker_url)

        _assert_size(2, "celery", broker_url=broker_url)
        assert list(celery_macro._held_tasks) == [broker_url]
        assert pools.get_limit() == 7
    finally:
        pools.set_limit(previous)


def test_job_queue_size_reports_a_failing_worker_count(celery_app, monkeypatch):
    control = _held_tasks_control()
    control.error = OperationalError("broker down")
    monkeypatch.setattr(celery_app, "control", control)

    with pytest.raises(SampleIncompleteError):
        job_queue_size("celery", celery_app=celery_app)

    deadline = time.monotonic() + _SIZE_WAIT_S
    message = ""
    while "broker down" not in message and time.monotonic() < deadline:
        with pytest.raises(SampleIncompleteError) as raised:
            job_queue_size("celery", celery_app=celery_app)
        message = str(raised.value)
        time.sleep(_SIZE_POLL_S)

    assert message == (
        "Celery has no recent count of the tasks its workers hold. "
        "The last refresh raised OperationalError: broker down."
    )
    assert job_queue_size("celery", celery_app=celery_app, skip_working=True) == 0


def test_job_queue_size_drops_the_sample_when_the_counts_are_stale(
    celery_app, monkeypatch
):
    control = _held_tasks_control()
    monkeypatch.setattr(celery_app, "control", control)
    _assert_size(3, "celery", celery_app=celery_app)

    control.error = RuntimeError("workers unreachable")
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_MAX_AGE", 0.1)

    deadline = time.monotonic() + _SIZE_WAIT_S
    seen = None
    while "RuntimeError: workers unreachable" not in str(seen):
        assert time.monotonic() < deadline, seen
        try:
            seen = job_queue_size("celery", celery_app=celery_app)
        except SampleIncompleteError as error:
            seen = error
        time.sleep(_SIZE_POLL_S)

    assert isinstance(seen, SampleIncompleteError)


def _execute_until_recorded(entry, series):
    deadline = time.monotonic() + _SIZE_WAIT_S
    flushed = {}
    while series not in flushed.get("worker", {}) and time.monotonic() < deadline:
        time.sleep(_SIZE_POLL_S)
        sample_plan(entry)
        flushed = HireFire.configuration.buffer.flush()
    return flushed


def test_plan_skip_working_samples_the_broker_and_records_wrk_from_the_workers(
    celery_app, monkeypatch, caplog
):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", celery_app.conf.broker_url)
    celery_app.send_task("test_task", queue="celery")
    celery_app.send_task("test_task", queue="celery")
    _assert_size(2, "celery", broker_url=celery_app.conf.broker_url, skip_working=True)
    entry = {
        "name": "worker",
        "adapter": "celery",
        "strategy": "jqs",
        "queues": ["celery"],
        "options": {"skip_working": True},
    }

    sample_plan(entry)

    flushed = HireFire.configuration.buffer.flush()
    assert list(flushed["worker"]["jqs"].values())[-1] == 2
    assert "wrk" not in flushed["worker"]
    assert len(threads_named(_HELD_THREAD)) == 1

    flushed = _execute_until_recorded(entry, "wrk")
    assert list(flushed["worker"]["jqs"].values())[-1] == 2
    assert list(flushed["worker"]["wrk"].values())[-1] == 0
    assert len(threads_named(_HELD_THREAD)) == 1
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "hirefire_resource"
        and "Plan samples for" not in record.getMessage()
    ] == [
        "[HireFire] Counting the tasks Celery workers hold. "
        "Samples that need the count start when the first count arrives."
    ]


def test_plan_without_skip_working_drops_samples_until_the_workers_are_counted(
    celery_app, monkeypatch, caplog
):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", celery_app.conf.broker_url)
    celery_app.send_task("test_task", queue="celery")
    _assert_size(1, "celery", broker_url=celery_app.conf.broker_url, skip_working=True)
    entry = {
        "name": "worker",
        "adapter": "celery",
        "strategy": "jqs",
        "queues": ["celery"],
    }

    sample_plan(entry)

    def logged():
        return [
            (record.levelno, record.getMessage())
            for record in caplog.records
            if record.name == "hirefire_resource"
            and "Plan samples for" not in record.getMessage()
        ]

    assert HireFire.configuration.buffer.flush() == {}
    assert logged() == [
        (
            logging.INFO,
            "[HireFire] Counting the tasks Celery workers hold. "
            "Samples that need the count start when the first count arrives.",
        )
    ]

    deadline = time.monotonic() + _SIZE_WAIT_S
    flushed = {}
    while "jqs" not in flushed.get("worker", {}) and time.monotonic() < deadline:
        time.sleep(_SIZE_POLL_S)
        sample_plan(entry)
        flushed = HireFire.configuration.buffer.flush()

    assert list(flushed["worker"]["jqs"].values())[-1] == 1
    assert "wrk" not in flushed["worker"]
    assert len(logged()) == 1


def test_plan_jql_records_wrk_once_the_workers_are_counted(celery_app, monkeypatch):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", celery_app.conf.broker_url)
    entry = {
        "name": "worker",
        "adapter": "celery",
        "strategy": "jql",
        "queues": ["celery"],
        "options": {"skip_working": True},
    }

    sample_plan(entry)

    flushed = HireFire.configuration.buffer.flush()
    assert list(flushed["worker"]["jql"].values())[-1] == 0
    assert "wrk" not in flushed["worker"]

    flushed = _execute_until_recorded(entry, "wrk")
    assert list(flushed["worker"]["jql"].values())[-1] == 0
    assert list(flushed["worker"]["wrk"].values())[-1] == 0
    assert len(threads_named(_HELD_THREAD)) == 1


@contextmanager
def _worker(broker_url):
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "--app",
            "celery_worker_app",
            "worker",
            "--pool",
            "threads",
            "--concurrency",
            "1",
            "--queues",
            "celery",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--loglevel",
            "ERROR",
        ],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env={**os.environ, "HIREFIRE_TEST_BROKER_URL": broker_url},
    )
    try:
        yield
    finally:
        process.kill()
        process.wait()


def test_job_queue_size_counts_the_tasks_a_real_worker_holds(celery_app, monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_TIMEOUT", 1.0)
    monkeypatch.setattr(sys.modules[__name__], "_SIZE_WAIT_S", 30.0)
    broker_url = celery_app.conf.broker_url

    for _ in range(3):
        celery_app.send_task("hirefire.test.hold", queue="celery")
    celery_app.send_task(
        "hirefire.test.hold",
        queue="celery",
        eta=datetime.now(UTC) + timedelta(hours=1),
    )
    for _ in range(2):
        celery_app.send_task("hirefire.test.hold", queue="mailer")
    _assert_size(4, "celery", broker_url=broker_url, skip_working=True)

    with _worker(broker_url):
        _assert_size(0, "celery", broker_url=broker_url, skip_working=True)
        _assert_size(2, "celery", "mailer", celery_app=celery_app, skip_working=True)
        assert celery_macro._held_tasks == {}

        with pytest.raises(SampleIncompleteError):
            job_queue_size("celery", celery_app=celery_app)
        with pytest.raises(SampleIncompleteError):
            job_queue_size("celery", broker_url=broker_url)
        assert len(threads_named(_HELD_THREAD)) == 2

        _assert_size(3, "celery", celery_app=celery_app)
        _assert_size(5, "celery", "mailer", celery_app=celery_app)
        _assert_size(3, "celery", broker_url=broker_url)
        _assert_size(5, "celery", "mailer", broker_url=broker_url)

        assert job_queue_working("celery", celery_app=celery_app) == 3
        assert job_queue_working("celery", "mailer", celery_app=celery_app) == 3
        assert job_queue_working("celery", broker_url=broker_url) == 3
        assert job_queue_working("mailer", broker_url=broker_url) == 0
        assert len(threads_named(_HELD_THREAD)) == 2

        celery_app.send_task(
            "hirefire.test.hold",
            queue="celery",
            eta=datetime.now(UTC) + timedelta(seconds=2),
        )
        _assert_size(0, "celery", broker_url=broker_url, skip_working=True)
        wait_until(
            lambda: job_queue_working("celery", celery_app=celery_app) == 4,
            seconds=30.0,
        )
        wait_until(
            lambda: job_queue_working("celery", broker_url=broker_url) == 4,
            seconds=30.0,
        )
        _assert_size(4, "celery", celery_app=celery_app)
        _assert_size(4, "celery", broker_url=broker_url)


def test_a_real_inspect_call_waits_only_while_its_budget_lasts(celery_app, monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_TIMEOUT", 1.0)
    monkeypatch.setattr(sys.modules[__name__], "_SIZE_WAIT_S", 30.0)
    for _ in range(3):
        celery_app.send_task("hirefire.test.hold", queue="celery")

    with _worker(celery_app.conf.broker_url):
        _assert_size(3, "celery", celery_app=celery_app)

        monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_BUDGET", 0.0)
        started = time.monotonic()
        celery_macro._inspect_held_tasks(celery_app, None)
        assert time.monotonic() - started < 1.0

        monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_BUDGET", 2.0)
        started = time.monotonic()
        assert celery_macro._inspect_held_tasks(celery_app, None) == {"celery": 3}
        assert time.monotonic() - started >= 1.5


def _clear_broker_env(monkeypatch):
    for key in (
        "HIREFIRE_CELERY_BROKER_URL",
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
        monkeypatch.delenv(key, raising=False)


def test_a_blank_variable_of_the_broker_ladder_is_absent(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("CELERY_BROKER_URL", "  ")
    monkeypatch.setenv("REDIS_URL", " redis://redis-url/0 ")

    assert _resolve_broker_url(None) == "redis://redis-url/0"

    monkeypatch.setenv("REDIS_URL", "")

    assert _resolve_broker_url(None) == "amqp://guest:guest@localhost:5672"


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
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://celery-broker/0")
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", "redis://hirefire/0")
    assert _resolve_broker_url(None) == "redis://celery-broker/0"

    monkeypatch.delenv("CELERY_BROKER_URL")
    assert _resolve_broker_url(None) == "amqp://amqp-url"

    monkeypatch.delenv("AMQP_URL")
    assert _resolve_broker_url(None) == "amqp://rabbitmq-url"

    monkeypatch.delenv("RABBITMQ_URL")
    assert _resolve_broker_url(None) == "amqp://bigwig"

    monkeypatch.delenv("RABBITMQ_BIGWIG_URL")
    assert _resolve_broker_url(None) == "amqp://cloudamqp"

    monkeypatch.delenv("CLOUDAMQP_URL")
    assert _resolve_broker_url(None) == "rediss://redis-tls/0"

    monkeypatch.delenv("REDIS_TLS_URL")
    assert _resolve_broker_url(None) == "redis://redis-url/0"

    monkeypatch.delenv("REDIS_URL")
    assert _resolve_broker_url(None) == "redis://redistogo/0"

    monkeypatch.delenv("REDISTOGO_URL")
    assert _resolve_broker_url(None) == "redis://rediscloud/0"

    monkeypatch.delenv("REDISCLOUD_URL")
    assert _resolve_broker_url(None) == "redis://openredis/0"


def test_without_a_url_in_the_environment_the_local_rabbitmq_is_read(monkeypatch):
    _clear_broker_env(monkeypatch)

    assert _resolve_broker_url(None) == "amqp://guest:guest@localhost:5672"
    assert _resolve_broker_url("") == "amqp://guest:guest@localhost:5672"


@pytest.mark.parametrize(
    "url, options",
    [
        ("redis://host/0", {"socket_timeout", "socket_connect_timeout"}),
        ("rediss://host/0", {"socket_timeout", "socket_connect_timeout"}),
        ("amqp://host", {"read_timeout", "write_timeout"}),
        ("amqps://host", {"read_timeout", "write_timeout"}),
        ("pyamqp://host", {"read_timeout", "write_timeout"}),
        (
            "sqs://host",
            {
                "socket_timeout",
                "socket_connect_timeout",
                "read_timeout",
                "write_timeout",
            },
        ),
    ],
)
def test_a_sample_connection_times_out_after_five_seconds_on_every_transport(
    url, options
):
    assert celery_macro._sample_transport_options(url) == dict.fromkeys(options, 5.0)


def test_resolve_broker_url_explicit_wins_over_env(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://from-env/0")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://celery-broker/0")
    assert _resolve_broker_url("redis://explicit/0") == "redis://explicit/0"


DEAD_BROKER_URL = "redis://127.0.0.1:1/0"


def test_an_explicit_broker_url_wins_over_celery_broker_url(celery_app, monkeypatch):
    broker_url = celery_app.conf.broker_url
    celery_app.send_task("test_task", queue="celery")
    monkeypatch.setenv("CELERY_BROKER_URL", DEAD_BROKER_URL)

    _assert_size(1, "celery", broker_url=broker_url, skip_working=True)
    assert_float_seconds(job_queue_latency("celery", broker_url=broker_url))
    _assert_size(1, "celery", broker_url=broker_url)
    assert job_queue_working("celery", broker_url=broker_url) == 0


def test_celery_broker_url_wins_over_the_fallback_list(celery_app, monkeypatch):
    broker_url = celery_app.conf.broker_url
    celery_app.send_task("test_task", queue="celery")
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("AMQP_URL", "amqp://guest:guest@127.0.0.1:1")
    monkeypatch.setenv("REDIS_URL", DEAD_BROKER_URL)
    monkeypatch.setenv("CELERY_BROKER_URL", broker_url)

    _assert_size(1, "celery", skip_working=True)
    assert_float_seconds(job_queue_latency("celery"))


def test_a_plan_broker_url_wins_over_celery_broker_url(celery_app, monkeypatch):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", celery_app.conf.broker_url)
    celery_app.send_task("test_task", queue="celery")
    monkeypatch.setenv("CELERY_BROKER_URL", DEAD_BROKER_URL)
    entry = {
        "name": "worker",
        "adapter": "celery",
        "strategy": "jqs",
        "queues": ["celery"],
        "options": {"skip_working": True},
    }

    sample_plan(entry)

    flushed = HireFire.configuration.buffer.flush()
    assert list(flushed["worker"]["jqs"].values())[-1] == 1


def test_hirefire_celery_broker_url_is_plan_only(monkeypatch):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", "redis://hf/0")
    monkeypatch.setenv("REDIS_URL", "redis://local/0")
    assert _resolve_broker_url(None) == "redis://local/0"
    assert celery_macro.plan_connection_options() == {"broker_url": "redis://hf/0"}


def test_every_name_that_the_macro_declares_public_exists():
    assert missing_public_names(celery_macro) == []


def test_the_name_that_1_x_exported_for_the_amqp_library_is_kept():
    assert celery_macro.AMQP_AVAILABLE is True


def test_job_queue_latency_rabbitmq_future_run_at_is_float_zero():
    class Message:
        headers = {"run_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat()}
        delivery_tag = 7

    class FakeChannel:
        def basic_get(self, queue):
            return Message()

        def send_method(self, method, format, arguments):
            pass

    latency = _job_queue_latency_rabbitmq(FakeChannel(), "celery")

    assert_float_seconds(latency)
    assert latency == 0


def _follow(monkeypatch, app):
    monkeypatch.setattr(_state, "_get_active_apps", lambda: (app,))
    monkeypatch.setattr(_state, "default_app", None)
    return celery_macro.plan_connection_options()


def test_job_queue_latency_reads_through_a_celery_app(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(job_queue_latency("celery", celery_app=celery_app), 4, enqueued_at)
    _assert_latency(
        job_queue_latency("celery", "mailer", celery_app=celery_app), 8, enqueued_at
    )


@pytest.mark.asyncio
async def test_async_job_queue_latency_reads_through_a_celery_app(celery_app):
    enqueued_at = enqueue_for_job_queue_latency_with_job(celery_app)

    _assert_latency(
        await async_job_queue_latency("mailer", celery_app=celery_app), 8, enqueued_at
    )


def test_job_queue_latency_takes_a_broker_url_or_a_celery_app_and_not_both(celery_app):
    with pytest.raises(ValueError, match="Cannot specify both"):
        job_queue_latency(
            "celery", broker_url=celery_app.conf.broker_url, celery_app=celery_app
        )


def test_a_plan_sample_reads_the_app_it_follows_over_a_connection_of_its_own(
    celery_app, monkeypatch
):
    celery_app.send_task("test_task", queue="celery")
    _assert_size(1, "celery", celery_app=celery_app, skip_working=True)
    settings = dict(celery_app.conf.broker_transport_options)
    opened = []
    connection_for_read = celery_app.connection_for_read

    def recording(**options):
        opened.append((options, connection_for_read(**options)))
        return opened[-1][1]

    def pooled(*args, **kwargs):
        raise AssertionError("a plan sample took a connection of the pool of the app")

    options = _follow(monkeypatch, celery_app)
    monkeypatch.setattr(celery_app, "connection_for_read", recording)
    monkeypatch.setattr(celery_app, "connection_or_acquire", pooled)

    assert job_queue_size("celery", skip_working=True, **options) == 1
    assert job_queue_latency("celery", **options) >= 0

    timeouts = dict.fromkeys(
        ("socket_timeout", "socket_connect_timeout", "read_timeout", "write_timeout"),
        5.0,
    )
    assert [asked for asked, _ in opened] == [
        {"transport_options": timeouts, "connect_timeout": 5.0}
    ] * 2
    for _, connection in opened:
        assert connection.transport_options == {**settings, **timeouts}
        assert connection.connect_timeout == 5.0
        assert not connection.connected
    assert celery_app.conf.broker_transport_options == settings


def test_following_an_app_in_a_plan_does_not_affect_direct_caller_celery_app(
    monkeypatch,
):
    app = Celery("host", broker="redis://localhost:6379/0", set_as_current=False)
    calls = []

    class FakeChannel:
        is_open = True
        priority_steps = (0,)

        class client:
            @staticmethod
            def lrange(_name, _start, _end):
                return []

        def _size(self, _queue):
            return 3

        def _q_for_pri(self, queue, _priority):
            return queue

        def close(self):
            pass

    class FakeConnection:
        def __init__(self, kind):
            self.kind = kind

        def _ensure_connection(self, **_kwargs):
            calls.append(self.kind)

        def connect(self):
            calls.append(self.kind)

        def channel(self):
            return FakeChannel()

        def release(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

    monkeypatch.setattr(
        app, "connection_for_read", lambda **_opts: FakeConnection("followed")
    )
    monkeypatch.setattr(app, "connection_or_acquire", lambda: FakeConnection("caller"))

    options = _follow(monkeypatch, app)

    assert job_queue_size("celery", skip_working=True, **options) == 3
    assert job_queue_latency("celery", **options) == 0.0
    assert job_queue_size("celery", skip_working=True, celery_app=app) == 3
    assert job_queue_latency("celery", celery_app=app) == 0.0

    assert calls == ["followed", "followed", "caller", "caller"]


def test_a_plan_sample_follows_the_celery_app_of_the_process_and_says_so(
    celery_app, monkeypatch, caplog
):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("REDIS_URL", DEAD_BROKER_URL)
    celery_app.send_task("test_task", queue="celery")
    _assert_size(1, "celery", celery_app=celery_app, skip_working=True)
    _follow(monkeypatch, celery_app)
    entry = {
        "name": "worker",
        "adapter": "celery",
        "strategy": "jqs",
        "queues": ["celery"],
        "options": {"skip_working": True},
    }

    sample_plan(entry)

    flushed = HireFire.configuration.buffer.flush()
    assert list(flushed["worker"]["jqs"].values())[-1] == 1
    assert (
        '[HireFire] Plan samples for "celery" read the Celery app of this process.'
        in [record.getMessage() for record in caplog.records]
    )


def test_the_tasks_a_real_worker_holds_are_counted_through_the_app_a_plan_follows(
    celery_app, monkeypatch
):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_INSPECT_TIMEOUT", 1.0)
    monkeypatch.setattr(sys.modules[__name__], "_SIZE_WAIT_S", 30.0)
    options = _follow(monkeypatch, celery_app)
    for _ in range(3):
        celery_app.send_task("hirefire.test.hold", queue="celery")
    replies = set(celery_app.control.mailbox.unclaimed)

    with _worker(celery_app.conf.broker_url):
        _assert_size(3, "celery", **options)
        assert job_queue_working("celery", **options) == 3
        _assert_size(0, "celery", skip_working=True, **options)

    assert set(celery_app.control.mailbox.unclaimed) <= replies


@pytest.mark.parametrize(
    "error", [AccessRefused("403", (60, 70)), RuntimeError("timeout")]
)
def test_rabbitmq_latency_nacks_peeked_tags_when_a_later_basic_get_fails(error):
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    nacked = []
    calls = 0

    class FakeChannel:
        def basic_get(self, _queue):
            nonlocal calls
            calls += 1
            if calls == 1:
                return SimpleNamespace(delivery_tag=11, headers={"run_at": future})
            raise error

        def send_method(self, _method, _sig, args):
            nacked.append(args[0])

    with pytest.raises(type(error)):
        _job_queue_latency_rabbitmq(FakeChannel(), "celery")

    assert nacked == [11]


def test_rabbitmq_latency_nacks_all_peeked_tags_and_propagates_first_nack_error():
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    due = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    nacked = []
    messages = iter(
        [
            SimpleNamespace(delivery_tag=21, headers={"run_at": future}),
            SimpleNamespace(delivery_tag=22, headers={"run_at": due}),
        ]
    )

    class FakeChannel:
        def basic_get(self, _queue):
            return next(messages)

        def send_method(self, _method, _sig, args):
            nacked.append(args[0])
            if args[0] == 21:
                raise RuntimeError("nack 21 failed")

    with pytest.raises(RuntimeError, match="nack 21 failed"):
        _job_queue_latency_rabbitmq(FakeChannel(), "celery")

    assert nacked == [21, 22]


def test_resolve_broker_url_treats_blank_explicit_url_as_unset_and_strips_whitespace(
    monkeypatch,
):
    _clear_broker_env(monkeypatch)
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://from-env/0")

    assert _resolve_broker_url("   ") == "redis://from-env/0"
    assert _resolve_broker_url("  redis://explicit/1  ") == "redis://explicit/1"


def test_mitigate_connection_reset_error_options_and_exhaustion(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))

    once_calls = []

    @celery_macro.mitigate_connection_reset_error(retries=0, delay=0)
    def once():
        once_calls.append(1)
        return 1

    assert once() == 1
    assert len(once_calls) == 1

    delayed_calls = []

    @celery_macro.mitigate_connection_reset_error(retries=3, delay=0.5)
    def resets_twice():
        delayed_calls.append(1)
        if len(delayed_calls) < 3:
            raise ConnectionResetError("reset")
        return "done"

    assert resets_twice() == "done"
    assert slept == [0.5, 0.5]

    exhausted_calls = []

    @celery_macro.mitigate_connection_reset_error(retries=2)
    def always_reset():
        exhausted_calls.append(1)
        raise ConnectionResetError("reset")

    with pytest.raises(ConnectionResetError):
        always_reset()
    assert len(exhausted_calls) == 2

    broken_calls = []

    @celery_macro.mitigate_connection_reset_error(retries=3)
    def broken():
        broken_calls.append(1)
        raise BrokenPipeError("pipe")

    with pytest.raises(BrokenPipeError):
        broken()
    assert len(broken_calls) == 1


def _app(name="host"):
    return Celery(name, set_as_current=False)


def _process_has(monkeypatch, *apps, default=None):
    monkeypatch.setattr(_state, "_get_active_apps", lambda: apps)
    monkeypatch.setattr(_state, "default_app", default)


@pytest.fixture
def prefix():
    prefix = f"hirefire-{uuid.uuid4().hex}:"
    yield prefix
    client = redis.Redis.from_url(redis_url)
    for key in client.scan_iter(f"{prefix}*"):
        client.delete(key)


def test_plan_connection_options_empty_without_env():
    assert celery_macro.plan_connection_options() == {}


def test_run_at_header_signal_preserves_eta():
    headers = {"eta": "2026-08-26T11:00:00+00:00", "task": "test_task"}

    run_at_header_signal(headers=headers)

    assert headers["run_at"] == headers["eta"]
    assert headers["task"] == "test_task"


def test_run_at_header_signal_sets_current_time_without_eta():
    headers = {"task": "test_task"}

    run_at_header_signal(headers=headers)

    parsed = datetime.fromisoformat(headers["run_at"])
    assert parsed.tzinfo is not None
    assert headers["task"] == "test_task"


def test_plan_connection_options_ignore_blank(monkeypatch):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", "   ")
    assert celery_macro.plan_connection_options() == {}


def test_plan_options_allowlist_skip_working_for_jqs():
    options = celery_macro.plan_options(
        "jqs", {"skip_working": True, "broker_url": "redis://other/0"}
    )

    assert options == {"skip_working": True}


def test_plan_options_keep_a_false_skip_working():
    assert celery_macro.plan_options("jqs", {"skip_working": False}) == {
        "skip_working": False
    }


def test_plan_options_drop_a_non_boolean_skip_working():
    assert celery_macro.plan_options("jqs", {"skip_working": "true"}) == {}
    assert celery_macro.plan_options("jqs", {"skip_working": 1}) == {}
    assert celery_macro.plan_options("jqs", {"skip_working": None}) == {}
    assert celery_macro.plan_options("jqs", None) == {}


def test_plan_options_jql_never_receives_skip_working():
    assert celery_macro.plan_options("jql", {"skip_working": True}) == {}


def test_sample_wave_hooks_default_to_noops():
    assert celery_macro.before_sample_job_queues is hooks.before_sample_job_queues
    assert celery_macro.after_sample_job_queues is hooks.after_sample_job_queues
    assert celery_macro.before_sample_job_queues() is None
    assert celery_macro.after_sample_job_queues("token") is None


def test_reinit_after_fork_is_the_macros_own_hook():
    assert celery_macro.reinit_after_fork is not hooks.reinit_after_fork
    assert celery_macro.reinit_after_fork() is None


def test_plan_source_is_the_url_a_plan_sample_reads_without_its_credentials(
    monkeypatch,
):
    monkeypatch.setenv("CELERY_BROKER_URL", "amqp://user:secret@env-host:5672/vhost")

    assert celery_macro.plan_source() == "amqp://***@env-host:5672/vhost"
    assert celery_macro.plan_source(broker_url="redis://hf/1") == "redis://hf/1"


def test_a_plan_sample_follows_the_one_celery_app_of_the_process(monkeypatch):
    app = _app()
    _process_has(monkeypatch, app)

    assert celery_macro.plan_connection_options() == {"celery_app": app}


def test_a_plan_sample_reads_by_url_when_the_process_has_several_celery_apps(
    monkeypatch,
):
    _process_has(monkeypatch, _app("first"), _app("second"))

    assert celery_macro.plan_connection_options() == {}


def test_an_app_the_macro_built_is_not_an_app_of_the_process(monkeypatch):
    app = _app()
    owned = celery_macro._owned_celery_app("redis://localhost:6379/0")

    _process_has(monkeypatch, owned)
    assert celery_macro.plan_connection_options() == {}

    _process_has(monkeypatch, owned, app)
    assert celery_macro.plan_connection_options() == {"celery_app": app}


def test_the_fallback_app_of_celery_is_not_an_app_of_the_process(monkeypatch):
    app = _app()
    fallback = Celery("default", fixups=[], set_as_current=False)

    _process_has(monkeypatch, fallback, default=fallback)
    assert celery_macro.plan_connection_options() == {}

    _process_has(monkeypatch, fallback, app, default=fallback)
    assert celery_macro.plan_connection_options() == {"celery_app": app}


def test_the_default_app_of_the_process_is_followed_among_several(monkeypatch):
    worker = _app("worker")
    _process_has(monkeypatch, _app("other"), worker, default=worker)

    assert celery_macro.plan_connection_options() == {"celery_app": worker}


def test_a_default_app_that_the_process_set_is_followed_whatever_it_looks_like(
    monkeypatch,
):
    named_default = _app("default")
    named_default.set_as_current = True
    _process_has(monkeypatch, _app("other"), named_default, default=named_default)
    assert celery_macro.plan_connection_options() == {"celery_app": named_default}

    not_current = _app("proj")
    _process_has(monkeypatch, _app("other"), not_current, default=not_current)
    assert celery_macro.plan_connection_options() == {"celery_app": not_current}


def test_an_app_that_looks_like_the_fallback_and_is_not_the_default_counts(
    monkeypatch,
):
    app = _app("default")
    _process_has(monkeypatch, app)

    assert celery_macro.plan_connection_options() == {"celery_app": app}


def test_hirefire_celery_broker_url_wins_over_the_app_of_the_process(monkeypatch):
    monkeypatch.setenv("HIREFIRE_CELERY_BROKER_URL", "redis://hf/0")
    _process_has(monkeypatch, _app())

    assert celery_macro.plan_connection_options() == {"broker_url": "redis://hf/0"}


def test_a_list_of_apps_that_changes_while_it_is_read_is_read_again(monkeypatch):
    app = _app()
    reads = []

    def changing():
        reads.append(1)
        if len(reads) == 1:
            raise RuntimeError("Set changed size during iteration")
        return (app,)

    _process_has(monkeypatch)
    monkeypatch.setattr(_state, "_get_active_apps", changing)

    assert celery_macro.plan_connection_options() == {"celery_app": app}


def test_a_list_of_apps_that_cannot_be_read_leaves_the_sample_to_the_url(monkeypatch):
    def changing():
        raise RuntimeError("Set changed size during iteration")

    _process_has(monkeypatch)
    monkeypatch.setattr(_state, "_get_active_apps", changing)
    assert celery_macro.plan_connection_options() == {}

    monkeypatch.delattr(_state, "_get_active_apps")
    assert celery_macro.plan_connection_options() == {}
    assert celery_macro.plan_source(broker_url=None).startswith(("amqp://", "redis://"))


def test_plan_source_names_the_celery_app_a_plan_sample_follows():
    assert (
        celery_macro.plan_source(celery_app=_app("proj"))
        == 'the Celery app "proj" of this process'
    )
    assert (
        celery_macro.plan_source(celery_app=Celery(set_as_current=False))
        == "the Celery app of this process"
    )


def test_plan_source_says_why_no_app_is_followed_when_the_process_has_several(
    monkeypatch,
):
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://env-host/0")

    _process_has(monkeypatch, _app("first"), _app("second"))
    assert celery_macro.plan_source() == (
        "redis://env-host/0 from the environment, since this process has 2 Celery apps"
    )
    assert celery_macro.plan_source(broker_url="redis://hf/1") == "redis://hf/1"

    _process_has(monkeypatch, _app())
    assert celery_macro.plan_source() == "redis://env-host/0"


def test_the_key_of_the_oldest_task_has_the_prefix_that_the_client_does_not_add():
    def channel(*prefixed, **attributes):
        client = SimpleNamespace(PREFIXED_SIMPLE_COMMANDS=list(prefixed))
        return SimpleNamespace(client=client, **attributes)

    with_prefix = {"global_keyprefix": "app:"}
    assert celery_macro._list_key(channel("LLEN", **with_prefix), "q") == "app:q"
    assert celery_macro._list_key(channel("LRANGE", **with_prefix), "q") == "q"
    assert celery_macro._list_key(channel("LLEN", global_keyprefix=None), "q") == "q"
    assert celery_macro._list_key(channel("LLEN"), "q") == "q"
    assert celery_macro._list_key(SimpleNamespace(client=object()), "q") == "q"


def test_a_celery_app_with_a_key_prefix_is_read_under_its_prefix(prefix):
    queue = f"queue-{uuid.uuid4().hex}"
    app = Celery("prefixed", broker=redis_url, set_as_current=False)
    app.conf.broker_pool_limit = None
    app.conf.broker_transport_options = {"global_keyprefix": prefix}
    eta = datetime.now(UTC) - timedelta(seconds=30)
    app.send_task("test_task", queue=queue, eta=eta)

    assert celery_macro.job_queue_size(queue, celery_app=app, skip_working=True) == 1
    assert 29 <= celery_macro.job_queue_latency(queue, celery_app=app) <= 60
    assert (
        celery_macro.job_queue_size(queue, broker_url=redis_url, skip_working=True) == 0
    )
    assert celery_macro.job_queue_latency(queue, broker_url=redis_url) == 0


def test_a_priority_list_of_an_app_with_a_key_prefix_is_read_under_its_prefix(prefix):
    queue = f"queue-{uuid.uuid4().hex}"
    app = Celery("prefixed", broker=redis_url, set_as_current=False)
    app.conf.broker_pool_limit = None
    app.conf.broker_transport_options = {"global_keyprefix": prefix}
    eta = datetime.now(UTC) - timedelta(seconds=30)
    app.send_task("test_task", queue=queue, priority=6, eta=eta)

    assert celery_macro.job_queue_size(queue, celery_app=app, skip_working=True) == 1
    assert 29 <= celery_macro.job_queue_latency(queue, celery_app=app) <= 60


FOLLOW_THE_APP_OF_THE_PROCESS = """
import json
import sys
import threading
from datetime import datetime, timedelta, timezone

from celery import Celery

from hirefire_resource.macro import celery as macro

broker, prefix, queue = sys.argv[1:4]
host = Celery("host", broker=broker)
host.conf.broker_transport_options = {"global_keyprefix": prefix}
eta = datetime.now(timezone.utc) - timedelta(seconds=30)
host.send_task("test_task", queue=queue, eta=eta)
result = {}


def sample():
    options = macro.plan_connection_options()
    result["follows"] = options["celery_app"].main
    result["source"] = macro.plan_source(**options)
    result["size"] = macro.job_queue_size(queue, skip_working=True, **options)
    result["latency"] = macro.job_queue_latency(queue, **options)
    result["size_by_url"] = macro.job_queue_size(
        queue, broker_url=broker, skip_working=True
    )


thread = threading.Thread(target=sample)
thread.start()
thread.join()
second = Celery("second", broker=broker, set_as_current=False)
result["with_a_second_app"] = macro.plan_connection_options()
result["source_with_a_second_app"] = macro.plan_source()
print(json.dumps(result))
"""


def test_a_process_with_one_celery_app_is_sampled_through_that_app(prefix):
    queue = f"queue-{uuid.uuid4().hex}"

    done = subprocess.run(
        [sys.executable, "-c", FOLLOW_THE_APP_OF_THE_PROCESS, redis_url, prefix, queue],
        env={**os.environ, "CELERY_BROKER_URL": redis_url},
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    result = json.loads(done.stdout.splitlines()[-1])
    assert 29 <= result.pop("latency") <= 60
    assert result == {
        "follows": "host",
        "source": 'the Celery app "host" of this process',
        "size": 1,
        "size_by_url": 0,
        "with_a_second_app": {},
        "source_with_a_second_app": (
            f"{redis_url} from the environment, since this process has 2 Celery apps"
        ),
    }


def test_samples_of_one_broker_url_share_one_app_and_add_no_app_to_celery():
    url = "redis://localhost:6379/9"
    first = _owned_celery_app(url)
    apps = len(_state._apps)

    assert _owned_celery_app(url) is first
    assert len(_state._apps) == apps
    assert _owned_celery_app("redis://localhost:6379/8") is not first


def test_a_fork_reset_makes_a_new_app_and_lock_for_a_broker_url():
    url = "redis://localhost:6379/7"
    inherited = _owned_celery_app(url)
    inherited_lock = celery_macro._owned_lock

    with inherited_lock:
        celery_macro.reinit_after_fork()

    assert celery_macro._owned_lock is not inherited_lock
    assert _owned_celery_app(url) is not inherited


def test_owned_celery_app_sets_redis_timeouts():
    app = _owned_celery_app("redis://localhost:6379/0")
    opts = dict(app.conf.broker_transport_options)
    assert opts["socket_timeout"] == _SAMPLE_BROKER_TIMEOUT
    assert opts["socket_connect_timeout"] == _SAMPLE_BROKER_TIMEOUT
    assert "read_timeout" not in opts
    assert app.conf.broker_connection_timeout == _SAMPLE_BROKER_TIMEOUT
    assert app.conf.broker_connection_retry is False
    assert app.conf.broker_connection_max_retries == 0


def test_owned_celery_app_sets_amqp_timeouts():
    app = _owned_celery_app("amqp://guest:guest@localhost:5672")
    opts = dict(app.conf.broker_transport_options)
    assert opts["read_timeout"] == _SAMPLE_BROKER_TIMEOUT
    assert opts["write_timeout"] == _SAMPLE_BROKER_TIMEOUT
    assert "socket_timeout" not in opts
    assert app.conf.broker_connection_timeout == _SAMPLE_BROKER_TIMEOUT


def test_caller_celery_app_is_not_given_sample_timeouts(monkeypatch):
    app = Celery(broker="redis://localhost:6379/0")
    app.conf.broker_transport_options = {"socket_timeout": 99}
    app.conf.broker_connection_timeout = 99

    def boom(*_args, **_kwargs):
        raise AssertionError("owned app must not be built for a caller celery_app")

    monkeypatch.setattr("hirefire_resource.macro.celery._owned_celery_app", boom)

    @contextmanager
    def skip_connect():
        raise OperationalError("skip")
        yield None

    monkeypatch.setattr(app, "connection_or_acquire", skip_connect)
    with pytest.raises(OperationalError):
        job_queue_size("celery", celery_app=app)
    assert app.conf.broker_transport_options == {"socket_timeout": 99}
    assert app.conf.broker_connection_timeout == 99
    assert _SAMPLE_BROKER_TIMEOUT != 99


def test_owned_redis_size_times_out_on_blackhole(monkeypatch):
    monkeypatch.setattr("hirefire_resource.macro.celery._SAMPLE_BROKER_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"redis://127.0.0.1:{port}/0"
        assert_sample_bounded(
            lambda: job_queue_size("celery", broker_url=url, skip_working=True),
            OperationalError,
        )


def test_owned_redis_latency_times_out_on_blackhole(monkeypatch):
    monkeypatch.setattr("hirefire_resource.macro.celery._SAMPLE_BROKER_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"redis://127.0.0.1:{port}/0"
        assert_sample_bounded(
            lambda: job_queue_latency("celery", broker_url=url),
            OperationalError,
        )


def test_owned_amqp_size_times_out_on_blackhole(monkeypatch):
    monkeypatch.setattr("hirefire_resource.macro.celery._SAMPLE_BROKER_TIMEOUT", 0.3)
    with blackhole_server() as port:
        url = f"amqp://guest:guest@127.0.0.1:{port}//"
        assert_sample_bounded(
            lambda: job_queue_size("celery", broker_url=url, skip_working=True),
            OperationalError,
        )


def test_an_app_a_plan_follows_keeps_its_settings_under_the_sample_timeouts(
    monkeypatch,
):
    app = Celery(broker="redis://localhost:6379/0", set_as_current=False)
    app.conf.broker_transport_options = {"socket_timeout": 99, "sep": ":"}
    app.conf.broker_connection_timeout = 99
    opened = []

    @contextmanager
    def skip_connect(connection):
        opened.append(connection)
        raise OperationalError("skip")
        yield None

    monkeypatch.setattr(celery_macro, "_opened", skip_connect)
    options = _follow(monkeypatch, app)

    with pytest.raises(OperationalError):
        job_queue_size("celery", **options)

    (connection,) = opened
    assert connection.transport_options == {
        "sep": ":",
        "socket_timeout": _SAMPLE_BROKER_TIMEOUT,
        "socket_connect_timeout": _SAMPLE_BROKER_TIMEOUT,
        "read_timeout": _SAMPLE_BROKER_TIMEOUT,
        "write_timeout": _SAMPLE_BROKER_TIMEOUT,
    }
    assert connection.connect_timeout == _SAMPLE_BROKER_TIMEOUT
    assert app.conf.broker_transport_options == {"socket_timeout": 99, "sep": ":"}
    assert app.conf.broker_connection_timeout == 99


@pytest.mark.parametrize("scheme", ["redis", "amqp"])
def test_an_app_a_plan_follows_times_out_on_blackhole(monkeypatch, scheme):
    monkeypatch.setattr("hirefire_resource.macro.celery._SAMPLE_BROKER_TIMEOUT", 0.3)
    with blackhole_server() as port:
        path = "0" if scheme == "redis" else "/"
        app = Celery(broker=f"{scheme}://127.0.0.1:{port}/{path}", set_as_current=False)
        options = _follow(monkeypatch, app)

        assert_sample_bounded(
            lambda: job_queue_size("celery", skip_working=True, **options),
            OperationalError,
        )
        assert_sample_bounded(
            lambda: job_queue_latency("celery", **options),
            OperationalError,
        )
