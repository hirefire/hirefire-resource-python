import logging
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from kombu.exceptions import OperationalError

from hirefire_resource import HireFire, plan
from hirefire_resource.errors import (
    MissingQueueError,
    SampleIncompleteError,
    SampleNotReadyError,
)
from hirefire_resource.macro import celery as celery_macro
from hirefire_resource.macro.celery import (
    _BudgetedConnection,
    _held_task_count,
    _HeldTasks,
    _inspect_held_tasks,
    async_job_queue_working,
    job_queue_working,
)
from tests.helpers import threads_named, wait_until

_WAIT_S = 5.0
_HELD_THREAD = "hirefire-celery-held-tasks"


def _task(queue, **extra):
    return {"id": "task", "delivery_info": {"routing_key": queue}, **extra}


class FakeInspect:
    def __init__(self, active=None, reserved=None):
        self._replies = {"active": active, "reserved": reserved}
        self.asked = []

    def __getattr__(self, name):
        def ask():
            self.asked.append(name)
            return self._replies[name]

        return ask


class RaisingInspect:
    def active(self):
        raise OperationalError("broker down")

    reserved = active


class FakeControl:
    def __init__(self, inspect=None, error=None, gate=None, delay=0.0):
        self.inspect_calls = []
        self.started_at = []
        self.reply = inspect if inspect is not None else FakeInspect()
        self.error = error
        self.gate = gate
        self.delay = delay
        self.mailbox = SimpleNamespace(
            producer_pool=object(), unclaimed={"ticket": ["late reply"]}
        )

    def inspect(self, **kwargs):
        self.inspect_calls.append(kwargs)
        self.started_at.append(time.monotonic())
        if self.delay:
            time.sleep(self.delay)
        if self.gate is not None:
            self.gate.wait(_WAIT_S)
        if self.error is not None:
            raise self.error
        return self.reply


class FakeConnection:
    def __init__(self):
        self.ensured = []
        self.connects = 0
        self.released = 0

    def _ensure_connection(self, **kwargs):
        self.ensured.append(kwargs)

    def connect(self):
        self.connects += 1

    def release(self):
        self.released += 1


class FakeApp:
    def __init__(self, control=None):
        self.control = control if control is not None else FakeControl()
        self.connections = []
        self.connection_urls = []
        self.pooled = FakeConnection()

    def connection_or_acquire(self):
        return nullcontext(self.pooled)

    def connection(self, url):
        self.connection_urls.append(url)
        self.connections.append(FakeConnection())
        return self.connections[-1]


class FollowedApp(FakeApp):
    def __init__(self, control=None):
        super().__init__(control)
        self.asked = []

    def connection_for_read(self, **options):
        self.asked.append(options)
        self.connections.append(FakeConnection())
        return self.connections[-1]


class LateReplies:
    def __init__(self, control):
        self._control = control

    def active(self):
        self._control.mailbox.unclaimed["of this pass"] = ["late reply"]

    reserved = active


def _when_ready(call):
    def ready():
        try:
            return (call(),)
        except SampleIncompleteError:
            return None

    return wait_until(ready, seconds=_WAIT_S, message="no counts in time")[0]


def _count_when_ready(app, url, queues):
    return _when_ready(lambda: _held_task_count(app, url, queues))


def _working_when_ready(*queues, **options):
    return _when_ready(lambda: job_queue_working(*queues, **options))


@pytest.fixture(autouse=True)
def fast_refresh(monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_REFRESH_INTERVAL", 0.01)
    yield
    celery_macro.reinit_after_fork()
    for thread in threads_named(_HELD_THREAD):
        thread.join(_WAIT_S)
    assert threads_named(_HELD_THREAD) == []


def test_counts_active_and_reserved_tasks_by_queue():
    inspect = FakeInspect(
        active={"worker-1": [_task("celery")], "worker-2": [_task("mailer")]},
        reserved={"worker-1": [_task("celery"), _task("celery")], "worker-2": []},
    )

    counts = _inspect_held_tasks(FakeApp(FakeControl(inspect)), None)

    assert counts == {"celery": 3, "mailer": 1}


def test_does_not_ask_the_workers_for_their_scheduled_tasks():
    inspect = FakeInspect()

    _inspect_held_tasks(FakeApp(FakeControl(inspect)), None)

    assert inspect.asked == ["active", "reserved"]


def test_skips_a_collection_that_no_worker_answered():
    inspect = FakeInspect(active={"worker-1": [_task("celery")]}, reserved=None)

    assert _inspect_held_tasks(FakeApp(FakeControl(inspect)), None) == {"celery": 1}


def test_counts_nothing_when_no_worker_answers():
    assert _inspect_held_tasks(FakeApp(), None) == {}


def test_skips_a_task_it_cannot_read():
    inspect = FakeInspect(
        active={
            "worker-1": [
                _task("celery"),
                {"id": "no-delivery-info"},
                {"id": "no-routing-key", "delivery_info": {}},
                _task(None),
                "not-a-task",
            ]
        },
        reserved={"worker-1": {"error": "unknown command"}, "worker-2": None},
    )

    assert _inspect_held_tasks(FakeApp(FakeControl(inspect)), None) == {"celery": 1}


def test_inspects_a_caller_app_with_a_timeout_over_one_pooled_connection():
    app = FakeApp()

    _inspect_held_tasks(app, None)

    (call,) = app.control.inspect_calls
    assert call["timeout"] == 1.0
    assert isinstance(call["connection"], _BudgetedConnection)
    assert call["connection"]._connection is app.pooled
    assert app.pooled.connects == 1
    assert app.connections == []


def test_inspects_an_owned_app_over_its_own_bounded_connection():
    app = FakeApp()
    _HeldTasks("redis://broker/0", app, "redis://broker/0")

    _inspect_held_tasks(app, "redis://broker/0")

    (connection,) = app.connections
    assert app.connection_urls == ["redis://broker/0"]
    (call,) = app.control.inspect_calls
    assert call["timeout"] == 1.0
    assert isinstance(call["connection"], _BudgetedConnection)
    assert call["connection"]._connection is connection
    assert connection.ensured == [
        {"max_retries": 0, "interval_start": 0, "reraise_as_library_errors": True}
    ]
    assert connection.released == 1
    assert app.control.mailbox.producer_pool is None


def test_an_owned_app_forgets_the_replies_that_came_after_their_call_ended():
    app = FakeApp()

    _inspect_held_tasks(app, "redis://broker/0")

    assert app.control.mailbox.unclaimed == {}


def test_an_owned_app_forgets_late_replies_when_a_call_raises():
    app = FakeApp(FakeControl(inspect=RaisingInspect()))

    with pytest.raises(OperationalError):
        _inspect_held_tasks(app, "redis://broker/0")

    assert app.control.mailbox.unclaimed == {}


def test_a_caller_app_keeps_the_replies_its_mailbox_holds():
    app = FakeApp()

    _inspect_held_tasks(app, None)

    assert app.control.mailbox.unclaimed == {"ticket": ["late reply"]}


def test_a_caller_app_forgets_the_late_replies_that_arrive_during_a_pass():
    control = FakeControl()
    control.reply = LateReplies(control)

    _inspect_held_tasks(FakeApp(control), None)

    assert control.mailbox.unclaimed == {"ticket": ["late reply"]}


def test_inspects_an_app_a_plan_follows_over_a_bounded_connection_of_its_own():
    app = FollowedApp()

    _inspect_held_tasks(app, None, followed=True)

    (connection,) = app.connections
    timeouts = dict.fromkeys(
        ("socket_timeout", "socket_connect_timeout", "read_timeout", "write_timeout"),
        5.0,
    )
    assert app.asked == [{"transport_options": timeouts, "connect_timeout": 5.0}]
    (call,) = app.control.inspect_calls
    assert call["timeout"] == 1.0
    assert call["connection"]._connection is connection
    assert connection.ensured == [
        {"max_retries": 0, "interval_start": 0, "reraise_as_library_errors": True}
    ]
    assert connection.released == 1
    assert app.pooled.connects == 0


def test_an_app_a_plan_follows_forgets_the_replies_of_its_own_pass_only():
    control = FakeControl()
    control.reply = LateReplies(control)

    _inspect_held_tasks(FollowedApp(control), None, followed=True)

    assert control.mailbox.unclaimed == {"ticket": ["late reply"]}


def test_an_app_a_plan_follows_forgets_the_replies_of_a_pass_that_raised():
    control = FakeControl()

    class Raising(LateReplies):
        def active(self):
            super().active()
            raise OperationalError("broker down")

    control.reply = Raising(control)

    with pytest.raises(OperationalError):
        _inspect_held_tasks(FollowedApp(control), None, followed=True)

    assert control.mailbox.unclaimed == {"ticket": ["late reply"]}


def test_an_app_a_plan_follows_keeps_its_producer_pool():
    app = FollowedApp()
    pool = app.control.mailbox.producer_pool

    _HeldTasks("key", app, None, followed=True)
    _inspect_held_tasks(app, None, followed=True)

    assert app.control.mailbox.producer_pool is pool


def test_followed_and_caller_held_task_counts_use_their_own_connections_for_the_same_app(
    monkeypatch,
):
    from celery import _state

    app = FollowedApp(FakeControl(FakeInspect(active={"worker-1": [_task("celery")]})))
    app.main = "host"
    app.set_as_current = True
    monkeypatch.setattr(_state, "_get_active_apps", lambda: (app,))
    monkeypatch.setattr(_state, "default_app", None)

    options = celery_macro.plan_connection_options()
    assert options == {"celery_app": app}
    assert options == celery_macro.plan_connection_options()

    assert _working_when_ready("celery", **options) == 1
    assert len(app.connections) >= 1
    assert app.pooled.connects == 0

    assert _working_when_ready("celery", celery_app=app) == 1
    assert app.pooled.connects >= 1


def test_a_caller_app_keeps_its_producer_pool():
    app = FakeApp()
    producer_pool = app.control.mailbox.producer_pool

    _HeldTasks(id(app), app, None)

    assert app.control.mailbox.producer_pool is producer_pool


def test_an_owned_connection_is_released_when_inspect_raises():
    app = FakeApp(FakeControl(error=OperationalError("broker down")))

    with pytest.raises(OperationalError):
        _inspect_held_tasks(app, "redis://broker/0")

    assert app.connections[0].released == 1


def test_count_raises_until_a_pass_has_stored_counts():
    inspect = FakeInspect(active={"worker-1": [_task("celery"), _task("mailer")]})
    held = _HeldTasks("key", FakeApp(FakeControl(inspect)), None)

    with pytest.raises(SampleNotReadyError) as raised:
        held.count({"celery"})
    assert str(raised.value) == "Celery has not counted the tasks its workers hold yet."

    held._refresh()

    assert held.count({"celery"}) == 1
    assert held.count({"celery", "mailer"}) == 2
    assert held.count({"other"}) == 0


def test_count_raises_when_the_counts_are_older_than_30_seconds():
    held = _HeldTasks("key", FakeApp(), None)
    held._refresh()
    assert held.count({"celery"}) == 0

    held._counted_at = time.monotonic() - 29
    assert held.count({"celery"}) == 0

    held._counted_at = time.monotonic() - 31
    with pytest.raises(SampleIncompleteError) as raised:
        held.count({"celery"})
    assert not isinstance(raised.value, SampleNotReadyError)


def test_no_count_within_30_seconds_of_the_start_is_an_error():
    held = _HeldTasks("key", FakeApp(), None)

    held._started_at = time.monotonic() - 29
    with pytest.raises(SampleNotReadyError):
        held.count({"celery"})

    held._started_at = time.monotonic() - 31
    with pytest.raises(SampleIncompleteError) as raised:
        held.count({"celery"})
    assert not isinstance(raised.value, SampleNotReadyError)
    assert str(raised.value) == (
        "Celery has no recent count of the tasks its workers hold."
    )


def test_a_failed_pass_keeps_the_previous_counts():
    control = FakeControl(FakeInspect(active={"worker-1": [_task("celery")]}))
    held = _HeldTasks("key", FakeApp(control), None)
    held._refresh()
    counted_at = held._counted_at

    control.error = OperationalError("broker down")
    held._refresh()

    assert held.count({"celery"}) == 1
    assert held._counted_at == counted_at

    held._counted_at = time.monotonic() - 31
    with pytest.raises(SampleIncompleteError) as raised:
        held.count({"celery"})
    assert str(raised.value) == (
        "Celery has no recent count of the tasks its workers hold. "
        "The last refresh raised OperationalError: broker down."
    )


def test_a_failed_first_pass_reports_the_error_without_credentials():
    error = OperationalError("cannot reach amqp://user:secret@broker:5672//")
    held = _HeldTasks("key", FakeApp(FakeControl(error=error)), None)

    held._refresh()

    with pytest.raises(SampleIncompleteError) as raised:
        held.count({"celery"})
    assert not isinstance(raised.value, SampleNotReadyError)
    assert "OperationalError: cannot reach amqp://***@broker:5672//" in str(
        raised.value
    )
    assert "secret" not in str(raised.value)


def test_a_successful_pass_clears_the_error():
    control = FakeControl(error=OperationalError("broker down"))
    held = _HeldTasks("key", FakeApp(control), None)
    held._refresh()

    control.error = None
    held._refresh()
    held._counted_at = time.monotonic() - 31

    with pytest.raises(SampleIncompleteError) as raised:
        held.count({"celery"})
    assert str(raised.value) == (
        "Celery has no recent count of the tasks its workers hold."
    )


def test_the_first_call_starts_the_thread_and_has_no_count_yet():
    inspect = FakeInspect(reserved={"worker-1": [_task("celery")]})
    app = FakeApp(FakeControl(inspect))
    assert threads_named(_HELD_THREAD) == []

    with pytest.raises(SampleNotReadyError):
        _held_task_count(app, None, {"celery"})

    assert len(threads_named(_HELD_THREAD)) == 1
    assert threads_named(_HELD_THREAD)[0].daemon
    assert _count_when_ready(app, None, {"celery"}) == 1


def _first_count_lines(caplog):
    return [
        record
        for record in caplog.records
        if "Counting the tasks Celery workers hold" in record.getMessage()
    ]


def test_the_wait_for_the_first_count_logs_one_info_line(caplog):
    caplog.set_level(logging.DEBUG, logger="hirefire_resource")
    gate = threading.Event()
    inspect = FakeInspect(reserved={"worker-1": [_task("celery")]})
    app = FakeApp(FakeControl(inspect, gate=gate))

    for _ in range(4):
        with pytest.raises(SampleNotReadyError):
            _held_task_count(app, None, {"celery"})

    (line,) = _first_count_lines(caplog)
    assert line.levelno == logging.INFO
    assert line.getMessage() == (
        "[HireFire] Counting the tasks Celery workers hold. "
        "Samples that need the count start when the first count arrives."
    )
    assert [record for record in caplog.records if record.levelno > logging.INFO] == []

    gate.set()
    assert _count_when_ready(app, None, {"celery"}) == 1
    assert len(_first_count_lines(caplog)) == 1


def test_a_restarted_thread_logs_the_wait_again(caplog, monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_IDLE_TIMEOUT", 0.1)
    app = FakeApp()

    _count_when_ready(app, None, {"celery"})
    (thread,) = threads_named(_HELD_THREAD)
    thread.join(_WAIT_S)
    assert len(_first_count_lines(caplog)) == 1

    _count_when_ready(app, None, {"celery"})
    assert len(_first_count_lines(caplog)) == 2


def test_one_thread_per_caller_app():
    first, second = FakeApp(), FakeApp()

    for _ in range(3):
        _count_when_ready(first, None, {"celery"})
    assert list(celery_macro._held_tasks) == [id(first)]
    assert len(threads_named(_HELD_THREAD)) == 1

    _count_when_ready(second, None, {"celery"})
    assert list(celery_macro._held_tasks) == [id(first), id(second)]
    assert len(threads_named(_HELD_THREAD)) == 2


def test_one_thread_per_broker_url_for_owned_apps():
    first = FakeApp()
    again = FakeApp()
    other = FakeApp()

    _count_when_ready(first, "redis://broker/0", {"celery"})
    _count_when_ready(again, "redis://broker/0", {"celery"})
    assert list(celery_macro._held_tasks) == ["redis://broker/0"]
    assert again.control.inspect_calls == []

    _count_when_ready(other, "redis://broker/1", {"celery"})
    assert list(celery_macro._held_tasks) == ["redis://broker/0", "redis://broker/1"]
    assert len(threads_named(_HELD_THREAD)) == 2


def test_the_next_pass_starts_one_interval_after_the_last_one_started(monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_REFRESH_INTERVAL", 0.3)
    app = FakeApp(FakeControl(delay=0.2))

    _count_when_ready(app, None, {"celery"})
    wait_until(lambda: len(app.control.started_at) >= 3, seconds=_WAIT_S)

    first, second, third = app.control.started_at[:3]
    assert 0.25 <= second - first < 0.45
    assert 0.25 <= third - second < 0.45


def test_the_thread_stops_when_no_call_has_asked_for_the_idle_timeout(monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_IDLE_TIMEOUT", 0.1)
    app = FakeApp()

    _count_when_ready(app, None, {"celery"})
    (thread,) = threads_named(_HELD_THREAD)
    thread.join(_WAIT_S)

    assert not thread.is_alive()
    assert celery_macro._held_tasks == {}

    with pytest.raises(SampleIncompleteError):
        _held_task_count(app, None, {"celery"})
    assert len(threads_named(_HELD_THREAD)) == 1
    assert threads_named(_HELD_THREAD)[0] is not thread


def test_a_call_within_the_idle_timeout_keeps_the_thread(monkeypatch):
    monkeypatch.setattr(celery_macro, "_HELD_TASKS_IDLE_TIMEOUT", 0.3)
    app = FakeApp()

    _count_when_ready(app, None, {"celery"})
    (thread,) = threads_named(_HELD_THREAD)
    deadline = time.monotonic() + 0.6
    while time.monotonic() < deadline:
        _held_task_count(app, None, {"celery"})
        time.sleep(0.02)

    assert thread.is_alive()
    assert threads_named(_HELD_THREAD) == [thread]


def test_a_dead_thread_is_replaced():
    app = FakeApp()
    _count_when_ready(app, None, {"celery"})
    stale = _HeldTasks(id(app), app, None)
    celery_macro._held_tasks[id(app)] = stale

    with pytest.raises(SampleIncompleteError):
        _held_task_count(app, None, {"celery"})

    held = celery_macro._held_tasks[id(app)]
    assert held is not stale
    assert held.thread.is_alive()


def test_reinit_after_fork_clears_the_counts_and_replaces_the_lock():
    app = FakeApp()
    _count_when_ready(app, None, {"celery"})
    (thread,) = threads_named(_HELD_THREAD)
    inherited_lock = celery_macro._held_tasks_lock

    with inherited_lock:
        celery_macro.reinit_after_fork()

    assert celery_macro._held_tasks == {}
    assert celery_macro._held_tasks_lock is not inherited_lock
    with pytest.raises(SampleIncompleteError):
        _held_task_count(app, None, {"celery"})
    thread.join(_WAIT_S)
    assert not thread.is_alive()


def test_the_plan_fork_hook_clears_the_counts():
    app = FakeApp()
    _count_when_ready(app, None, {"celery"})
    (thread,) = threads_named(_HELD_THREAD)

    plan.reinit_macros_after_fork(HireFire.configuration.logger)

    assert celery_macro._held_tasks == {}
    thread.join(_WAIT_S)
    assert not thread.is_alive()


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def time(self):
        return time.time()


class TricklingConnection(FakeConnection):
    def __init__(self, clock, seconds_per_reply):
        super().__init__()
        self.clock = clock
        self.seconds_per_reply = seconds_per_reply
        self.drained = []
        self.default_channel = object()

    def drain_events(self, **kwargs):
        self.drained.append(kwargs)
        self.clock.now += self.seconds_per_reply


class CollectingInspect:
    def __init__(self, connection):
        self.connection = connection
        self.replies = []

    def _collect(self):
        replies = 0
        while True:
            try:
                self.connection.drain_events(timeout=1.0)
            except TimeoutError:
                break
            replies += 1
        self.replies.append(replies)
        return {"worker-1": [_task("celery")]}

    def active(self):
        return self._collect()

    def reserved(self):
        return self._collect()


class CollectingControl(FakeControl):
    def inspect(self, **kwargs):
        self.reply = CollectingInspect(kwargs["connection"])
        return super().inspect(**kwargs)


def test_a_call_drains_with_its_timeout_unchanged_while_the_budget_lasts(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(celery_macro, "time", clock)
    connection = TricklingConnection(clock, 0.7)
    budgeted = _BudgetedConnection(connection)

    def call():
        while True:
            budgeted.drain_events(timeout=1.0)

    with pytest.raises(TimeoutError):
        budgeted.within_budget(call)

    assert connection.drained == [{"timeout": 1.0}] * 3
    assert clock.now == pytest.approx(102.1)


def test_each_call_gets_its_own_budget(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(celery_macro, "time", clock)
    connection = TricklingConnection(clock, 1.5)
    budgeted = _BudgetedConnection(connection)

    def call():
        budgeted.drain_events(timeout=1.0)
        budgeted.drain_events(timeout=1.0)
        with pytest.raises(TimeoutError):
            budgeted.drain_events(timeout=1.0)

    budgeted.within_budget(call)
    budgeted.within_budget(call)

    assert len(connection.drained) == 4


def test_a_budgeted_connection_passes_everything_else_to_the_connection():
    connection = TricklingConnection(FakeClock(), 0.7)
    budgeted = _BudgetedConnection(connection)

    assert budgeted.default_channel is connection.default_channel
    assert budgeted.connect == connection.connect
    with pytest.raises(AttributeError):
        _ = budgeted.no_such_attribute


def test_a_pass_ends_each_inspect_call_that_replies_never_stop_reaching(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(celery_macro, "time", clock)
    app = FakeApp(CollectingControl())
    app.pooled = TricklingConnection(clock, 0.7)

    counts = _inspect_held_tasks(app, None)

    assert app.control.reply.replies == [3, 3]
    assert counts == {"celery": 2}
    assert clock.now == pytest.approx(104.2)


def _holding_app():
    return FakeApp(
        FakeControl(
            FakeInspect(
                active={"worker-1": [_task("celery")], "worker-2": [_task("mailer")]},
                reserved={"worker-1": [_task("celery"), _task("celery")]},
            )
        )
    )


def test_job_queue_working_returns_the_stored_held_task_count():
    app = _holding_app()

    with pytest.raises(SampleNotReadyError):
        job_queue_working("celery", celery_app=app)

    working = _working_when_ready("celery", celery_app=app)
    assert type(working) is int
    assert working == 3
    assert _working_when_ready("mailer", celery_app=app) == 1
    assert _working_when_ready("celery", "mailer", celery_app=app) == 4
    assert _working_when_ready("other", celery_app=app) == 0
    assert job_queue_working("celery", celery_app=app) == _held_task_count(
        app, None, {"celery"}
    )
    assert len(threads_named(_HELD_THREAD)) == 1


def test_job_queue_working_requires_queue_names():
    with pytest.raises(MissingQueueError):
        job_queue_working(celery_app=FakeApp())

    assert threads_named(_HELD_THREAD) == []


def test_job_queue_working_rejects_a_celery_app_with_a_broker_url():
    with pytest.raises(ValueError, match="Cannot specify both"):
        job_queue_working("celery", celery_app=FakeApp(), broker_url="redis://broker/0")

    assert threads_named(_HELD_THREAD) == []


@pytest.mark.asyncio
async def test_async_job_queue_working_returns_the_stored_held_task_count():
    app = _holding_app()
    assert _working_when_ready("celery", celery_app=app) == 3

    assert await async_job_queue_working("celery", celery_app=app) == 3
    assert await async_job_queue_working("celery", "mailer", celery_app=app) == 4


def test_a_task_sent_through_native_delayed_delivery_counts_under_its_queue():
    delayed = {
        "delivery_info": {
            "exchange": "celery_delayed_delivery",
            "routing_key": "0." * 26 + "1.1.celery",
        },
        "id": "active-1",
    }
    plain = {
        "delivery_info": {"exchange": "", "routing_key": "celery"},
        "id": "active-2",
    }
    dotted = {"delivery_info": {"routing_key": "0.1.mailer"}, "id": "active-3"}
    app = FakeApp(
        FakeControl(FakeInspect(active={"worker@host": [delayed, plain, dotted]}))
    )

    assert _inspect_held_tasks(app, None) == {
        "celery": 2,
        "0.1.mailer": 1,
    }
