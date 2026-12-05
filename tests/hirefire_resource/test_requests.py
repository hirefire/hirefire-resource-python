from freezegun import freeze_time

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
