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
    monkeypatch.setattr(
        requests_module,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic),
    )
    monkeypatch.setattr(Requests, "TICK", 0.01)
    return clock


def _wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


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
        deadline = time.monotonic() + 5
        while requests.open_until() == 1000 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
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
            _wait_until(lambda: requests.open_until() == 1007)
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
        self.running = True
        self.delays = []

    def is_closed(self):
        return self.closed

    def is_running(self):
        return self.running and not self.closed

    def call_later(self, delay, callback, *arguments):
        self.delays.append(delay)
        self.tick = lambda: callback(*arguments)


def _ticks(monkeypatch, requests, loop):
    clock = [1000.0]
    now = SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0])
    monkeypatch.setattr(requests_module, "time", now)
    requests.attend(loop)

    def tick(second):
        clock[0] = second
        loop.tick()
        return requests.open_until()

    return clock, tick


def test_a_late_tick_names_no_second_after_a_request_and_the_next_on_time_does(
    monkeypatch,
):
    _, tick = _ticks(monkeypatch, Requests(), _Loop())

    assert tick(1001.0625) == 1001
    assert tick(1002.1875) == 1001
    assert tick(1017.0) == 1001
    assert tick(1019.5) == 1001
    assert tick(1020.5) == 1020


def test_a_request_names_its_second_before_the_next_tick(monkeypatch):
    requests = Requests()
    loop = _Loop()
    clock, tick = _ticks(monkeypatch, requests, loop)
    assert tick(1012.0) == 1000

    clock[0] = 1012.5
    requests.attend(loop)

    assert requests.open_until() == 1012
    assert loop.delays == [1.0, 1.0]


def test_a_request_that_was_not_measured_names_no_second(monkeypatch):
    requests = Requests()
    loop = _Loop()
    clock, tick = _ticks(monkeypatch, requests, loop)
    assert tick(1012.0) == 1000

    clock[0] = 1012.5
    requests.attend(loop, measured=False)
    assert requests.open_until() == 1000
    assert tick(1059.0) == 1000

    clock[0] = 1059.5
    requests.attend(loop, measured=False)
    assert tick(1062.0) == 1062


def test_an_event_loop_is_heard_from_a_request_that_was_not_measured(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()
    first = _Loop()
    requests.attend(first, measured=False)
    assert requests.open_until() == 1000
    first.closed = True
    clock[0] = 1004.0

    second = _Loop()
    requests.attend(second, measured=False)

    assert requests.open_until() == 1004
    assert second.delays == [Requests.TICK]


def test_a_late_tick_names_its_second_once_no_request_came_for_a_minute(monkeypatch):
    _, tick = _ticks(monkeypatch, Requests(), _Loop())

    assert tick(1059.0) == 1000
    assert tick(1070.0) == 1070
    assert tick(1082.0) == 1082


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

    second = _Loop()
    requests.attend(second)

    assert requests.open_until() == 1004


def test_a_closed_event_loop_is_let_go():
    requests = Requests()
    first = _Loop()
    gone = weakref.ref(first)
    requests.attend(first)
    first.closed = True

    second = _Loop()
    requests.attend(second)
    del first
    gc.collect()

    assert gone() is None


def test_an_event_loop_records_heard_atomically_before_scheduling(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    seen = []
    monkeypatch.setattr(
        requests, "_schedule", lambda loop: seen.append(requests.open_until())
    )

    loop = _Loop()
    requests.attend(loop)

    assert seen == [1000]


def test_a_fork_reset_forgets_when_an_event_loop_of_the_parent_was_heard(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()
    parent_loop = _Loop()
    requests.attend(parent_loop)
    requests.reinit_after_fork()
    assert requests.open_until() is None
    assert requests._heard is None

    clock[0] = 1005.0
    seen = []
    monkeypatch.setattr(
        requests, "_schedule", lambda loop: seen.append(requests.open_until())
    )

    child_loop = _Loop()
    requests.attend(child_loop)

    assert seen == [1005]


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


def test_a_stopped_but_unclosed_event_loop_is_not_leaked_and_does_not_freeze_open_until(
    monkeypatch,
):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    loop = asyncio.new_event_loop()
    gone = weakref.ref(loop)

    async def handle():
        requests.attend(asyncio.get_running_loop())

    loop.run_until_complete(handle())
    assert not loop.is_closed()
    assert not loop.is_running()
    assert requests.open_until() is None

    del loop
    gc.collect()
    assert gone() is None


def test_close_cancels_scheduled_timer_handles(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    cancelled = []

    async def app():
        loop = asyncio.get_running_loop()
        handles = []
        call_later = loop.call_later

        def tracking_call_later(delay, callback, *args):
            handle = call_later(delay, callback, *args)
            handles.append(handle)
            return handle

        monkeypatch.setattr(loop, "call_later", tracking_call_later)
        requests.attend(loop)
        assert len(handles) == 1
        assert not handles[0].cancelled()

        requests.close()
        cancelled.append(handles[0].cancelled())

    asyncio.run(app())

    assert cancelled == [True]


def test_close_from_another_thread_cancels_timer_handle_on_running_loop(monkeypatch):
    _clock(monkeypatch, 1000.0)
    monkeypatch.setattr(Requests, "TICK", 10.0)
    requests = Requests()
    attended = threading.Event()
    closed = threading.Event()
    handles = []

    async def run_loop():
        loop = asyncio.get_running_loop()
        call_later = loop.call_later

        def tracking_call_later(delay, callback, *args):
            handle = call_later(delay, callback, *args)
            if callback == requests._tick:
                handles.append(handle)
            return handle

        monkeypatch.setattr(loop, "call_later", tracking_call_later)
        requests.attend(loop)
        attended.set()
        while not closed.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)

    thread = threading.Thread(target=lambda: asyncio.run(run_loop()))
    thread.start()
    try:
        assert attended.wait(5)
        requests.close()
        closed.set()
    finally:
        closed.set()
        thread.join(5)

    assert len(handles) == 1
    assert handles[0].cancelled()


def test_attending_a_new_loop_has_no_stale_heard_window(monkeypatch):
    clock = _clock(monkeypatch, 1000.0)
    requests = Requests()

    async def first():
        requests.attend(asyncio.get_running_loop())

    asyncio.run(first())
    assert requests.open_until() is None

    clock[0] = 2000.0
    observed = []

    async def second():
        loop = asyncio.get_running_loop()
        schedule = requests._schedule

        def observing_schedule(target):
            observed.append(requests.open_until())
            return schedule(target)

        monkeypatch.setattr(requests, "_schedule", observing_schedule)
        requests.attend(loop)

    asyncio.run(second())

    assert observed == [2000]


def test_close_racing_schedule_cancels_the_newly_created_handle(monkeypatch):
    _clock(monkeypatch, 1000.0)
    requests = Requests()
    cancelled = []

    class FakeHandle:
        def cancel(self):
            cancelled.append(True)

    class RacingLoop(_Loop):
        def __init__(self):
            super().__init__()
            self.handles = []

        def call_later(self, delay, callback, *arguments):
            handle = FakeHandle()
            self.handles.append(handle)
            requests.close()
            return handle

    loop = RacingLoop()
    requests.attend(loop)

    assert cancelled == [True]
    assert requests.open_until() is None


def test_tick_after_loop_collected_is_a_noop():
    requests = Requests()
    loop = _Loop()
    ref = weakref.ref(loop)
    del loop
    gc.collect()

    requests._tick(ref, 0.0)
    assert requests.open_until() is None


def test_schedule_tolerates_runtime_error_and_unweakrefable_handle():
    requests = Requests()

    class BrokenLoop(_Loop):
        def call_later(self, delay, callback, *arguments):
            raise RuntimeError("loop closed")

    broken = BrokenLoop()
    requests.attend(broken)
    requests.close()

    class SlottedHandle:
        __slots__ = ()

        def cancel(self):
            pass

    class SlottedLoop(_Loop):
        def call_later(self, delay, callback, *arguments):
            return SlottedHandle()

    slotted = SlottedLoop()
    requests.attend(slotted)
    requests.close()
