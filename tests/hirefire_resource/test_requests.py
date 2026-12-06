import asyncio
import threading
import time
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
