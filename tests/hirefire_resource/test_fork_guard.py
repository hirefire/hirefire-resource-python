import logging
import threading
import time
from unittest.mock import patch

from hirefire_resource import fork_guard, plan
from hirefire_resource.client import Client
from hirefire_resource.log import safe_log
from tests.helpers import fork_and_report

_WAIT_S = 5


def _fork_from_a_thread():
    forked = {}

    def fork():
        forked["report"] = fork_and_report(lambda: "child fine")
        forked["at"] = time.monotonic()

    thread = threading.Thread(target=fork)
    thread.start()
    return thread, forked


def _held_elsewhere():
    taken = []

    def take():
        lock = fork_guard._lock
        taken.append(lock.acquire(blocking=False))
        if taken[0]:
            lock.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join(_WAIT_S)
    return not taken[0]


def test_a_fork_waits_for_a_log_line_in_progress():
    entered = threading.Event()
    release = threading.Event()

    class SlowHandler(logging.Handler):
        def emit(self, record):
            entered.set()
            release.wait(_WAIT_S)

    logger = logging.getLogger("hirefire-fork-guard-test")
    logger.addHandler(SlowHandler())
    logger.propagate = False
    writer = threading.Thread(target=safe_log, args=(logger, "error", "line"))
    writer.start()
    assert entered.wait(_WAIT_S)

    thread, forked = _fork_from_a_thread()
    time.sleep(0.2)
    released_at = time.monotonic()
    assert forked == {}
    release.set()
    thread.join(_WAIT_S)
    writer.join(_WAIT_S)

    assert forked["report"] == "child fine"
    assert forked["at"] >= released_at


def test_the_child_of_a_fork_has_a_free_guard_and_the_parent_gets_it_back():
    report = fork_and_report(lambda: _held_elsewhere())

    assert report == "False"
    assert not _held_elsewhere()


def test_a_connection_is_opened_while_the_guard_is_held():
    seen = []

    def open_held(self, uri, deadline):
        seen.append(_held_elsewhere())

    with patch.object(Client, "_open_held", open_held):
        Client.__new__(Client)._open(None, None)

    assert seen == [True]


def test_a_macro_is_imported_while_the_guard_is_held(monkeypatch):
    seen = []

    def import_module(name):
        seen.append(_held_elsewhere())
        return name

    monkeypatch.setattr(plan.importlib, "import_module", import_module)
    monkeypatch.setitem(plan.sys.modules, "rq", object())
    monkeypatch.setattr(plan, "_import_errors", {})

    assert plan.load_macro("rq") == plan.ADAPTERS["rq"]
    assert seen == [True]


def test_the_fork_hooks_are_registered_once(monkeypatch):
    registered = []
    monkeypatch.setattr(fork_guard, "_installed", False)
    monkeypatch.setattr(
        fork_guard.os, "register_at_fork", lambda **hooks: registered.append(hooks)
    )

    fork_guard.install()
    fork_guard.install()

    assert len(registered) == 1


def test_a_platform_without_fork_hooks_installs_none(monkeypatch):
    monkeypatch.setattr(fork_guard, "_installed", False)
    monkeypatch.delattr(fork_guard.os, "register_at_fork")

    fork_guard.install()

    assert not fork_guard._installed
