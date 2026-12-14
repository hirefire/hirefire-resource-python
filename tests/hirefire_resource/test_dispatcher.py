import os
import queue
import threading
import time
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from mocket import mocketize
from mocket.mockhttp import Entry

from hirefire_resource import HireFire, plan
from hirefire_resource.client import Client
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.dispatcher.session import Session
from tests.dispatcher_helpers import (
    INGEST_URL,
    IngestBodies,
    answer,
    capture_ingest_bodies,
    configure_web_and_workers,
    configure_web_only,
    configure_workers_only,
    ingest,
    loop_threads,
    request_paths,
    seconds_to,
    stub_lease,
)
from tests.helpers import at, log_messages, wait_until

pytestmark = pytest.mark.usefixtures("set_HIREFIRE_TOKEN")


@pytest.fixture(autouse=True)
def without_prefork_wait(monkeypatch):
    monkeypatch.setattr(Session, "PREFORK_WAIT", 0)


def sent(bodies, name, strategy, leaf):
    return any(
        leaf in entry["metrics"].get(strategy, {}).values()
        for body in bodies
        for entry in body
        if entry["name"] == name
    )


@mocketize
def test_starts_and_stops(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    dispatcher = configure_web_and_workers(monkeypatch)

    assert dispatcher.running() is False
    assert dispatcher.start() is True
    assert dispatcher.running() is True
    assert dispatcher.start() is False
    assert dispatcher.stop() is True
    assert dispatcher.running() is False
    assert dispatcher.stop() is False


@mocketize
def test_a_start_prepares_the_client_in_the_calling_thread_before_a_loop_runs(
    monkeypatch,
):
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    seen = []

    def prepare():
        seen.append(
            (threading.current_thread().name, loop_threads("hirefire-dispatch"))
        )

    monkeypatch.setattr(Client, "prepare", prepare)

    assert configure_web_only(monkeypatch).start() is True

    assert seen == [(threading.main_thread().name, [])]


@mocketize
def test_a_failed_thread_spawn_leaves_the_dispatcher_retryable(monkeypatch, caplog):
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)

    failure = RuntimeError("cannot spawn\nredis://:secret@host")
    with patch("threading.Thread.start", side_effect=failure):
        assert dispatcher.start() is False
        assert not dispatcher.running()
    assert log_messages(caplog) == [
        "[HireFire] Could not start dispatcher: "
        "RuntimeError: cannot spawn\\nredis://***@host"
    ]

    assert dispatcher.start()
    assert dispatcher.running()
    dispatcher.stop()


@mocketize
def test_a_start_without_package_metadata_warns_once_that_the_version_is_unknown(
    monkeypatch, caplog
):
    monkeypatch.setattr("hirefire_resource.version.VERSION", "unknown")
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)

    for _ in range(2):
        assert dispatcher.start()
        assert dispatcher.stop()

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        "[HireFire] The version of hirefire-resource is unknown, because the "
        "metadata of the package (its dist-info directory) is not installed. "
        "HireFire treats a client without a version as a legacy client. "
        "Install the package with its metadata."
    ]


@mocketize
def test_a_start_with_package_metadata_does_not_warn(monkeypatch, caplog):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)

    assert dispatcher.start()
    assert dispatcher.stop()

    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


@mocketize
def test_forked_child_restarts_the_dispatcher(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()

    child_pid = os.getpid() + 1
    with patch("os.getpid", return_value=child_pid):
        assert not dispatcher.running()
        assert dispatcher.start()
        assert dispatcher.running()
        dispatcher.stop()


@mocketize
def test_concurrent_starts_after_a_fork_abandon_inherited_state_once(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    parent_session = dispatcher._session
    assert parent_session is not None
    parent_session.halt()
    assert parent_session.join(5)

    child_pid = os.getpid() + 1
    abandoned = 0
    first_abandoning = threading.Event()
    second_in_start = threading.Event()
    release_first = threading.Event()
    results: list[bool] = []
    results_lock = threading.Lock()
    real_abandon = dispatcher.abandon_inherited_state

    def tracked_abandon():
        nonlocal abandoned
        abandoned += 1
        if abandoned == 1:
            first_abandoning.set()
            release_first.wait(5)
        real_abandon()

    def child_getpid():
        if threading.current_thread().name == "starter-2":
            second_in_start.set()
        return child_pid

    def starter():
        started = dispatcher.start()
        with results_lock:
            results.append(started)

    monkeypatch.setattr(dispatcher, "abandon_inherited_state", tracked_abandon)
    monkeypatch.setattr(os, "getpid", child_getpid)

    first = threading.Thread(target=starter, name="starter-1")
    second = threading.Thread(target=starter, name="starter-2")
    try:
        first.start()
        assert first_abandoning.wait(5)
        second.start()
        assert second_in_start.wait(5)
        time.sleep(0.05)
        release_first.set()
        first.join(5)
        second.join(5)

        assert abandoned == 1
        assert sorted(results) == [False, True]
        assert dispatcher.running()
        assert len(loop_threads("hirefire-dispatch")) == 1
    finally:
        release_first.set()
        dispatcher.stop(flush=False)


@mocketize
def test_start_after_a_fork_does_not_deadlock_when_dispatcher_mutex_was_held(
    monkeypatch,
):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    parent_session = dispatcher._session
    assert parent_session is not None
    parent_session.halt()
    assert parent_session.join(5)

    held = dispatcher._mutex
    held.acquire()
    results: list[bool] = []
    child_pid = os.getpid() + 1

    try:
        with patch("os.getpid", return_value=child_pid):
            starter = threading.Thread(
                target=lambda: results.append(dispatcher.start())
            )
            starter.start()
            starter.join(5)
            assert not starter.is_alive(), "start deadlocked on inherited mutex"
            assert results == [True]
            assert dispatcher._mutex is not held
            assert dispatcher.running()
            dispatcher.stop(flush=False)
    finally:
        held.release()


@mocketize
def test_started_thread_dispatches_until_stopped(monkeypatch):
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    dispatcher = configure_web_only(monkeypatch)
    dispatcher.start()

    wait_until(
        lambda: "/metrics/ingest" in request_paths(),
        seconds=5,
        message="dispatcher never POSTed to /metrics/ingest",
    )
    assert dispatcher.running()

    dispatcher.stop()
    assert not dispatcher.running()


@mocketize
def test_a_hung_worker_sampler_does_not_stall_web_dispatch():
    stub_lease(granted=True)
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    bodies = IngestBodies()

    entered = threading.Event()
    release = threading.Event()

    def hung_sampler():
        entered.set()
        release.wait(5)
        return 1

    config = HireFire.configuration
    config.dyno("web")
    config.dyno("worker", hung_sampler)
    dispatcher = config.dispatcher
    dispatcher.start()

    try:
        assert entered.wait(timeout=5), "worker sampler never started"
        config.buffer.sample("web", "rqt", 5)
        wait_until(
            lambda: any(entry["name"] == "web" for body in bodies for entry in body)
        )
    finally:
        release.set()
        dispatcher.stop()


@mocketize
def test_stop_flushes_the_buffer(monkeypatch):
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)

    with freeze_time(at(1000)):
        assert dispatcher.start()
        wait_until(lambda: len(bodies) == 1)
        HireFire.configuration.buffer.sample("web", "rqt", 7)
        dispatcher.stop()

    assert len(bodies) == 2
    assert bodies[1][0]["metrics"]["rqt"] == {"1000": [7.0, 1]}


@mocketize
def test_a_stop_closes_the_connection_of_each_loop(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    closed = []
    monkeypatch.setattr(Client, "close", lambda client: closed.append(client))
    dispatcher = configure_workers_only()

    assert dispatcher.start()
    wait_until(lambda: loop_threads("hirefire-lease"))
    dispatcher.stop()

    wait_until(lambda: len(closed) == 2)
    assert closed[0] is not closed[1]


@mocketize
def test_a_start_in_a_forked_child_drops_what_the_parent_buffered_and_begins_at_the_current_second(
    monkeypatch, caplog
):
    stub_lease()
    bodies = capture_ingest_bodies()
    monkeypatch.setenv("DYNO", "web.1")
    dispatcher = HireFire.configuration.dispatcher
    parent_cpu = HireFire.configuration.active_cpu_sources()[0]

    with freeze_time(at(1000)) as clock:
        assert dispatcher.start()
        wait_until(lambda: len(bodies) == 1)
        parent_session = dispatcher._session
        assert parent_session is not None
        parent_session.halt()
        assert parent_session.join(5)
        HireFire.configuration.buffer.sample("web", "rqt", 7)
        with patch("os.getpid", return_value=os.getpid() + 1):
            clock.move_to(at(1030))
            assert dispatcher.start()
            wait_until(lambda: len(bodies) == 2)
            dispatcher.stop(flush=False)

    assert caplog.text.count("Starting dispatcher.") == 2
    assert list(bodies[1][0]["metrics"]["rqt"]) == ["1030"]
    assert HireFire.configuration.active_cpu_sources()[0] is not parent_cpu


@mocketize
def test_the_first_start_sends_what_was_buffered_before_it(monkeypatch):
    stub_lease()
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)
    HireFire.configuration.buffer.sample("web", "rqt", 5)

    assert dispatcher.start()

    wait_until(lambda: sent(bodies, "web", "rqt", [5.0, 1]))
    dispatcher.stop()


@mocketize
def test_start_after_parent_stop_reinitializes_inherited_state(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    first_cpu = HireFire.configuration.active_cpu_sources()[0]

    dispatcher.stop(flush=False)

    with patch("os.getpid", return_value=os.getpid() + 1):
        assert dispatcher.start()
        assert HireFire.configuration.active_cpu_sources()[0] is not first_cpu
        dispatcher.stop()


@mocketize
def test_abandon_inherited_state_resets_always_on_sources(monkeypatch):
    stub_lease()
    dispatcher = configure_web_only(monkeypatch)
    cpu = HireFire.configuration.active_cpu_sources()[0]
    dispatcher.abandon_inherited_state()
    assert HireFire.configuration.active_cpu_sources()[0] is not cpu


@mocketize
def test_abandon_inherited_state_calls_reinit_macros_after_fork(monkeypatch):
    dispatcher = configure_web_only(monkeypatch)
    with patch.object(plan, "reinit_macros_after_fork") as reinit:
        dispatcher.abandon_inherited_state()
        reinit.assert_called_once_with(dispatcher._logger)
        assert reinit.call_args.args[0]() is HireFire.configuration.logger


@mocketize
def test_start_after_fork_calls_reinit_macros_after_fork(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()

    with (
        patch("os.getpid", return_value=os.getpid() + 1),
        patch.object(plan, "reinit_macros_after_fork") as reinit,
    ):
        assert dispatcher.start()
        reinit.assert_called_once_with(dispatcher._logger)
        assert reinit.call_args.args[0]() is HireFire.configuration.logger
        dispatcher.stop()


@mocketize
def test_concurrent_start_during_stop_is_rejected_then_retryable_even_if_a_starter_wins_after_stopping_clears():
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = HireFire.configuration.dispatcher
    assert dispatcher.start()

    in_stop = threading.Event()
    release_stop = threading.Event()
    session = dispatcher._session
    assert session is not None
    real_halt = session.halt

    def paused_halt(*args, **kwargs):
        in_stop.set()
        release_stop.wait(5)
        return real_halt(*args, **kwargs)

    session.halt = paused_halt

    stop_done = threading.Event()
    results: list[bool] = []
    results_lock = threading.Lock()

    def stopper():
        dispatcher.stop()
        stop_done.set()

    def starter():
        started = dispatcher.start()
        with results_lock:
            results.append(started)

    stop_thread = threading.Thread(target=stopper)
    stop_thread.start()
    assert in_stop.wait(5)
    assert dispatcher._stopping is True
    assert dispatcher.start() is False

    starters = [threading.Thread(target=starter) for _ in range(8)]
    for thread in starters:
        thread.start()
    release_stop.set()
    stop_thread.join(5)
    for thread in starters:
        thread.join(5)

    assert stop_done.is_set()
    assert len(results) == 8
    assert results.count(True) <= 1
    dispatcher.stop()
    assert not dispatcher.running()
    assert dispatcher.start()
    assert dispatcher.running()
    dispatcher.stop()


def test_a_stop_without_a_flush_returns_while_the_dispatch_loop_is_in_a_request(
    monkeypatch,
):
    in_request = threading.Event()
    release = threading.Event()

    def submit(_body):
        in_request.set()
        release.wait(5)
        return answer()

    dispatcher = configure_web_only(monkeypatch)

    try:
        with ingest(submit):
            assert dispatcher.start()
            assert in_request.wait(2)

            assert seconds_to(lambda: dispatcher.stop(flush=False)) < 1
            assert loop_threads("hirefire-dispatch")
    finally:
        release.set()


@mocketize
def test_start_replaces_a_dispatch_loop_that_ended(monkeypatch):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)

    with patch.object(Session, "_dispatch_loop", lambda session: None):
        assert dispatcher.start()
        wait_until(lambda: not dispatcher.running())

    assert dispatcher.start()
    assert dispatcher.running()
    assert len(loop_threads("hirefire-dispatch")) == 1
    dispatcher.stop()


@mocketize
def test_a_start_after_a_stop_runs_one_loop_of_each_kind():
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_workers_only()

    for _ in range(3):
        assert dispatcher.start()
        wait_until(lambda: loop_threads("hirefire-lease"))
        assert dispatcher.stop()
    assert dispatcher.start()
    wait_until(lambda: len(loop_threads("hirefire-lease")) == 1)

    assert len(loop_threads("hirefire-dispatch")) == 1
    dispatcher.stop()
    wait_until(
        lambda: not loop_threads("hirefire-dispatch")
        and not loop_threads("hirefire-lease")
    )


@mocketize
def test_stop_does_not_wait_for_a_sampler_that_hangs(caplog):
    stub_lease(granted=True)
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    entered = threading.Event()
    gate = threading.Event()

    def worker():
        entered.set()
        gate.wait(5)
        return 0

    HireFire.configuration.dyno("worker", worker)
    dispatcher = HireFire.configuration.dispatcher

    try:
        assert dispatcher.start()
        assert entered.wait(2)

        assert seconds_to(dispatcher.stop) < 1
        assert not dispatcher.running()
        assert "final flush is skipped" not in caplog.text
    finally:
        gate.set()


def test_stop_skips_the_final_flush_when_the_dispatch_loop_is_still_in_a_request(
    monkeypatch, caplog
):
    assert Dispatcher.JOIN_TIMEOUT == 5
    entered = threading.Event()
    gate = threading.Event()
    requests = []

    def submit(body):
        requests.append(body)
        entered.set()
        gate.wait(5)
        return answer()

    monkeypatch.setattr(Dispatcher, "JOIN_TIMEOUT", 0.05)
    dispatcher = configure_web_only(monkeypatch)

    try:
        with ingest(submit):
            assert dispatcher.start()
            assert entered.wait(2)

            assert seconds_to(dispatcher.stop) < 1
            assert (
                "The dispatch loop did not stop within 0.05 seconds. "
                "The final flush is skipped." in caplog.text
            )
            assert len(requests) == 1
            assert not dispatcher.running()
    finally:
        gate.set()


def test_a_stop_that_skipped_the_final_flush_leaves_no_connection_open_once_the_request_ends(
    monkeypatch,
):
    entered = threading.Event()
    gate = threading.Event()
    closed = []

    def submit(_body):
        entered.set()
        gate.wait(5)
        return answer()

    monkeypatch.setattr(Client, "close", lambda client: closed.append(client))
    monkeypatch.setattr(Dispatcher, "JOIN_TIMEOUT", 0.05)
    dispatcher = configure_web_only(monkeypatch)

    try:
        with ingest(submit):
            assert dispatcher.start()
            assert entered.wait(2)
            assert dispatcher.stop()
            assert closed == []
            gate.set()

            wait_until(lambda: len(closed) == 1)
    finally:
        gate.set()


@mocketize
def test_a_new_session_does_not_sample_while_a_round_of_the_stopped_session_is_still_running(
    monkeypatch,
):
    stub_lease(granted=True)
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    monkeypatch.setattr(Session, "TICK", 0.01)
    entered = queue.Queue()
    release = queue.Queue()
    rounds = []

    def worker():
        rounds.append(True)
        entered.put(True)
        release.get(timeout=5)
        return 1

    HireFire.configuration.dyno("worker", worker)
    dispatcher = HireFire.configuration.dispatcher

    try:
        assert dispatcher.start()
        entered.get(timeout=2)
        assert dispatcher.stop()
        assert dispatcher.start()
        time.sleep(0.2)
        assert len(rounds) == 1

        release.put(True)
        entered.get(timeout=2)
        assert len(rounds) == 2
        release.put(True)
        dispatcher.stop()
    finally:
        for _ in range(5):
            release.put(True)


@mocketize
def test_a_new_session_does_not_sample_while_the_stopped_one_is_still_starting_its_round(
    monkeypatch,
):
    stub_lease(granted=True)
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    monkeypatch.setattr(Session, "TICK", 0.01)
    entered = queue.Queue()
    release = queue.Queue()
    spawned = threading.Event()
    rounds = []
    start = threading.Thread.start

    def worker():
        rounds.append(True)
        entered.put(True)
        release.get(timeout=5)
        return 1

    def start_and_hold_the_first_sample_thread(thread):
        start(thread)
        if thread.name == "hirefire-sample" and len(rounds) < 2:
            spawned.wait(5)

    HireFire.configuration.dyno("worker", worker)
    dispatcher = HireFire.configuration.dispatcher

    try:
        with patch.object(
            threading.Thread, "start", start_and_hold_the_first_sample_thread
        ):
            assert dispatcher.start()
            entered.get(timeout=2)
            assert dispatcher.stop()
            assert dispatcher.start()
            time.sleep(0.2)
            assert len(rounds) == 1

            spawned.set()
            release.put(True)
            entered.get(timeout=2)
            assert len(rounds) == 2
            release.put(True)
            dispatcher.stop()
    finally:
        spawned.set()
        for _ in range(5):
            release.put(True)


@mocketize
def test_stop_without_flush_discards_the_buffer_and_posts_nothing_more(monkeypatch):
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)

    with freeze_time(at(1000)):
        assert dispatcher.start()
        wait_until(lambda: len(bodies) == 1)
        HireFire.configuration.buffer.sample("web", "rqt", 7)
        assert dispatcher.stop(flush=False)

    assert len(bodies) == 1
    assert HireFire.configuration.buffer.flush() == {}
    assert not dispatcher.running()


@mocketize
def test_stop_leaves_the_dispatcher_ready_to_start_again_when_the_final_flush_raises(
    monkeypatch,
):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)

    assert dispatcher.start()
    with patch.object(Session, "flush", side_effect=RuntimeError("flush failed")):
        with pytest.raises(RuntimeError):
            dispatcher.stop()

    assert dispatcher.start()
    assert dispatcher.running()
    dispatcher.stop()


def test_a_start_while_a_stop_is_in_progress_does_nothing(monkeypatch):
    dispatcher = configure_web_only(monkeypatch)
    stopper = threading.current_thread()
    first_pass = threading.Event()
    during_stop = []

    def submit(_body):
        if threading.current_thread() is stopper:
            during_stop.append(dispatcher.start())
        else:
            first_pass.set()
        return answer()

    with freeze_time(at(1000)), ingest(submit):
        assert dispatcher.start()
        assert first_pass.wait(5)
        HireFire.configuration.buffer.sample("web", "rqt", 5)
        dispatcher.stop()

    assert during_stop == [False]
    assert not dispatcher.running()
    assert loop_threads("hirefire-dispatch") == []


@mocketize
def test_a_start_after_a_stop_in_the_same_process_keeps_what_was_buffered_in_between(
    monkeypatch,
):
    stub_lease()
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    dispatcher.stop()
    HireFire.configuration.buffer.sample("web", "rqt", 7)

    assert dispatcher.start()

    wait_until(lambda: sent(bodies, "web", "rqt", [7.0, 1]))
    dispatcher.stop()


@mocketize
def test_abandoning_inherited_state_stops_reporting_and_empties_the_buffer(monkeypatch):
    stub_lease()
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)

    with freeze_time(at(1000)):
        assert dispatcher.start()
        wait_until(lambda: len(bodies) == 1)
        HireFire.configuration.buffer.sample("web", "rqt", 7)
        dispatcher.abandon_inherited_state()

    assert not dispatcher.running()
    assert not dispatcher.stop()
    assert HireFire.configuration.buffer.flush() == {}
    assert len(bodies) == 1
    assert dispatcher.start()
    dispatcher.stop()


@mocketize
def test_abandoning_inherited_state_ends_a_loop_of_the_inherited_session_that_still_runs(
    monkeypatch,
):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    session = dispatcher._session

    dispatcher.abandon_inherited_state()

    assert session.join(5)


def test_a_failure_while_abandoning_inherited_state_is_logged_and_does_not_raise(
    monkeypatch, caplog
):
    dispatcher = configure_web_only(monkeypatch)

    with patch.object(
        HireFire.configuration.buffer,
        "reinit_after_fork",
        side_effect=RuntimeError("reinit boom"),
    ):
        dispatcher.abandon_inherited_state()

    line = (
        "[HireFire] Could not abandon inherited dispatcher state: "
        "RuntimeError: reinit boom"
    )
    assert line in caplog.text


@mocketize
def test_a_stop_is_logged(monkeypatch, caplog):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_only(monkeypatch)
    dispatcher.start()

    dispatcher.stop()

    assert "[HireFire] Dispatcher stopped." in log_messages(caplog)


@mocketize
def test_the_loops_of_a_stopped_dispatcher_end_without_an_error(monkeypatch):
    raised = []
    monkeypatch.setattr(threading, "excepthook", raised.append)
    monkeypatch.setattr(Session, "TICK", 0.01)
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_and_workers(monkeypatch)
    dispatcher.start()
    wait_until(lambda: loop_threads("hirefire-lease"))

    dispatcher.stop()
    wait_until(
        lambda: not (
            loop_threads("hirefire-dispatch")
            or loop_threads("hirefire-lease")
            or loop_threads("hirefire-sample")
        )
    )

    assert raised == []


@mocketize
def test_a_start_ends_the_other_loops_of_a_session_whose_dispatch_loop_ended(
    monkeypatch,
):
    stub_lease()
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    dispatcher = configure_web_and_workers(monkeypatch)

    with patch.object(Session, "_dispatch_loop", Session._ensure_lease_loop):
        assert dispatcher.start()
        wait_until(lambda: loop_threads("hirefire-lease"))
        wait_until(lambda: not loop_threads("hirefire-dispatch"))
    left_behind = loop_threads("hirefire-lease")

    assert dispatcher.start()

    wait_until(lambda: not left_behind[0].is_alive())
    dispatcher.stop()


@mocketize
def test_a_sample_taken_in_a_forked_child_before_its_start_is_sent(monkeypatch):
    stub_lease()
    bodies = capture_ingest_bodies()
    dispatcher = configure_web_only(monkeypatch)
    assert dispatcher.start()
    assert dispatcher.stop()

    with patch("os.getpid", return_value=os.getpid() + 1):
        dispatcher.abandon_inherited_state()
        HireFire.configuration.buffer.sample("web", "rqt", 7)
        assert dispatcher.start()
        assert dispatcher.stop()

    assert sent(bodies, "web", "rqt", [7.0, 1])


def test_stop_resets_cached_request_source_so_token_removal_stops_sampling(
    monkeypatch,
):
    monkeypatch.setenv("DYNO", "web.1")
    config = HireFire.configuration
    with ingest(lambda _body: answer()):
        config.dispatcher.start()
        config.sample_request_queue_time(5)
        config.sample_request_queue_time(6)
        assert config._request_source is not None

        config.stop_dispatcher(flush=False)
        assert config._request_source is None

        monkeypatch.delenv("HIREFIRE_TOKEN", raising=False)
        assert not config.samples_requests()
        config.sample_request_queue_time(7)
        assert not config.dispatcher.running()
        assert config.buffer.flush() == {}


def test_stop_resets_cached_request_source_so_identity_change_takes_effect(
    monkeypatch,
):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "api")
    monkeypatch.setattr(Session, "report", lambda _self: None)
    config = HireFire.configuration
    with ingest(lambda _body: answer()):
        config.dispatcher.start()
        config.sample_request_queue_time(5)
        config.sample_request_queue_time(6)
        assert config._request_source is not None
        assert config._request_source.name == "api"

        config.stop_dispatcher(flush=False)
        monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "admin")
        config.sample_request_queue_time(7)
        config.sample_request_queue_time(8)

        assert config._request_source is not None
        assert config._request_source.name == "admin"
        assert "admin" in config.buffer.flush()
        config.stop_dispatcher(flush=False)


def test_concurrent_request_during_dispatcher_stop_does_not_leave_request_source_cached(
    monkeypatch,
):
    monkeypatch.setenv("DYNO", "web.1")
    config = HireFire.configuration
    with ingest(lambda _body: answer()):
        config.dispatcher.start()
        config.sample_request_queue_time(5)
        config.sample_request_queue_time(6)
        active_session = config.dispatcher._session
        join_entered = threading.Event()
        release_join = threading.Event()
        original_join = active_session.join

        def slow_join(timeout):
            join_entered.set()
            release_join.wait(5)
            return original_join(timeout)

        monkeypatch.setattr(active_session, "join", slow_join)
        stopper = threading.Thread(
            target=config.stop_dispatcher, kwargs={"flush": True}
        )
        stopper.start()
        assert join_entered.wait(5)

        try:
            config.sample_request_queue_time(9)
        finally:
            release_join.set()
            stopper.join(5)

    assert config._request_source is None
