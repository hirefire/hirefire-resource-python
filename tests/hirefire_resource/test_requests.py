import asyncio
import gc
import threading
import time
import weakref
from types import SimpleNamespace

from freezegun import freeze_time

from hirefire_resource import requests as requests_module
from hirefire_resource.requests import Requests, capacity
from tests.helpers import at


def test_a_single_threaded_server_has_one_slot():
    assert capacity({"wsgi.multithread": False}) == 1


def test_a_threaded_server_or_an_unknown_one_has_no_known_capacity():
    assert capacity({"wsgi.multithread": True}) is None
    assert capacity({}) is None
    assert capacity({"wsgi.multithread": 0}) is None


def test_a_process_with_a_free_slot_is_open():
    requests = Requests()
    assert requests.open_until() is None

    with freeze_time(at(1000)):
        requests.start(3)
        requests.start(3)

    assert requests.open_until() is None


def test_a_process_whose_every_slot_is_taken_is_open_until_its_last_start():
    requests = Requests()
    with freeze_time(at(1000)):
        requests.start(2)
    with freeze_time(at(1003)):
        requests.start(2)

    assert requests.open_until() == 1003


def test_a_finish_frees_a_slot_and_the_next_start_takes_it():
    requests = Requests()
    with freeze_time(at(1000)):
        requests.start(2)
        requests.start(2)
    with freeze_time(at(1005)):
        requests.finish()

    assert requests.open_until() is None

    with freeze_time(at(1007)):
        requests.start(2)

    assert requests.open_until() == 1007


def test_a_process_of_unknown_capacity_is_always_open():
    requests = Requests()
    with freeze_time(at(1000)):
        requests.start(None)

    assert requests.open_until() is None


def test_a_process_that_ever_ran_more_requests_than_its_capacity_is_always_open():
    requests = Requests()
    with freeze_time(at(1000)):
        requests.start(1)
        requests.start(1)
    with freeze_time(at(1001)):
        requests.finish()

    assert requests.open_until() is None


def test_a_finish_without_a_start_leaves_the_count_at_zero():
    requests = Requests()
    requests.finish()
    with freeze_time(at(1000)):
        requests.start(1)

    assert requests.open_until() == 1000


def test_a_fork_reset_forgets_the_requests_of_the_parent():
    requests = Requests()
    with freeze_time(at(1000)):
        requests.start(2)
        requests.start(2)

    requests.reinit_after_fork()

    assert requests.open_until() is None
    with freeze_time(at(1010)):
        requests.start(1)
    assert requests.open_until() == 1010


def _clock(monkeypatch, start):
    clock = [start]
    monkeypatch.setattr(requests_module, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(Requests, "TICK", 0.01)
    return clock


def test_an_event_loop_holds_its_process_from_the_last_second_it_ran(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()
    seen = []

    async def app():
        loop = asyncio.get_running_loop()
        requests.attend(loop)
        requests.attend(loop)
        seen.append(requests.open_until())
        clock[0] = 1005.0
        time.sleep(0.05)
        seen.append(requests.open_until())
        await asyncio.sleep(0.05)
        seen.append(requests.open_until())

    asyncio.run(app())

    assert seen == [1000, 1000, 1005]
    assert requests.open_until() is None


def test_a_process_with_two_event_loops_is_heard_while_one_of_them_runs(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()
    attended = threading.Event()
    stop = threading.Event()

    async def other():
        requests.attend(asyncio.get_running_loop())
        attended.set()
        while not stop.is_set():
            await asyncio.sleep(0.01)

    thread = threading.Thread(target=lambda: asyncio.run(other()))
    thread.start()
    seen = []
    try:

        async def blocked():
            attended.wait(5)
            requests.attend(asyncio.get_running_loop())
            clock[0] = 1007.0
            time.sleep(0.1)
            seen.append(requests.open_until())

        asyncio.run(blocked())
    finally:
        stop.set()
        thread.join(5)

    assert seen == [1007]


def test_a_fork_reset_forgets_the_event_loops_of_the_parent(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()

    async def app():
        requests.attend(asyncio.get_running_loop())
        requests.reinit_after_fork()
        await asyncio.sleep(0.05)
        return requests.open_until()

    assert asyncio.run(app()) is None


class _Loop:
    def __init__(self):
        self.closed = False
        self.delays = []

    def is_closed(self):
        return self.closed

    def call_later(self, delay, callback, *arguments):
        self.delays.append(delay)


def test_an_event_loop_is_heard_once_a_second_however_often_it_is_attended():
    requests = Requests()
    loop = _Loop()

    requests.attend(loop)
    requests.attend(loop)

    assert loop.delays == [1.0]


def test_a_second_event_loop_holds_its_process_once_the_first_is_closed(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()
    first = _Loop()
    requests.attend(first)
    first.closed = True
    clock[0] = 1004.0

    requests.attend(_Loop())

    assert requests.open_until() == 1004


def test_a_closed_event_loop_is_let_go():
    requests = Requests()
    first = _Loop()
    gone = weakref.ref(first)
    requests.attend(first)
    first.closed = True

    requests.attend(_Loop())
    del first
    gc.collect()

    assert gone() is None


def test_an_event_loop_holds_nothing_before_its_first_tick(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    seen = []
    monkeypatch.setattr(
        requests, "_tick", lambda loop: seen.append(requests.open_until())
    )

    requests.attend(_Loop())

    assert seen == [None]


def test_a_fork_reset_forgets_when_an_event_loop_of_the_parent_was_heard(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    requests.attend(_Loop())
    requests.reinit_after_fork()
    seen = []
    monkeypatch.setattr(
        requests, "_tick", lambda loop: seen.append(requests.open_until())
    )

    requests.attend(_Loop())

    assert seen == [None]


def test_a_fork_reset_frees_a_lock_that_a_thread_of_the_parent_held():
    requests = Requests()
    requests._mutex.acquire()

    requests.reinit_after_fork()
    answered = threading.Event()
    threading.Thread(
        target=lambda: (requests.open_until(), answered.set()), daemon=True
    ).start()

    assert answered.wait(5)


def test_close_stops_event_loop_ticks_from_rescheduling(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    scheduled = []

    class RecordingLoop(_Loop):
        def call_later(self, delay, callback, *arguments):
            super().call_later(delay, callback, *arguments)
            scheduled.append((callback, arguments))

    loop = RecordingLoop()
    requests.attend(loop)
    assert requests.open_until() == 1000
    assert len(scheduled) == 1

    requests.close()

    assert requests.open_until() is None
    callback, arguments = scheduled[0]
    callback(*arguments)
    assert len(scheduled) == 1
