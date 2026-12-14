import logging
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from hirefire_resource import client as client_module
from hirefire_resource import fork_guard, plan
from hirefire_resource.client import Client, Deadline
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
    with fork_guard._gate._cond:
        return fork_guard._gate._readers > 0 or fork_guard._gate._writer_active


def test_a_fork_waits_for_a_log_line_in_progress():
    entered = threading.Event()
    release = threading.Event()

    class SlowHandler(logging.Handler):
        def emit(self, record):
            entered.set()
            release.wait(_WAIT_S)

    logger = logging.getLogger("hirefire-fork-guard-test")
    handler = SlowHandler()
    logger.addHandler(handler)
    logger.propagate = False
    writer = threading.Thread(target=safe_log, args=(logger, "error", "line"))
    writer.start()
    try:
        assert entered.wait(_WAIT_S)

        thread, forked = _fork_from_a_thread()
        time.sleep(0.2)
        released_at = time.monotonic()
        assert forked == {}
        release.set()
        thread.join(_WAIT_S)
    finally:
        release.set()
        writer.join(_WAIT_S)
        logger.removeHandler(handler)

    assert forked["report"] == "child fine"
    assert forked["at"] >= released_at


def test_the_child_of_a_fork_has_a_free_guard_and_the_parent_gets_it_back():
    report = fork_and_report(lambda: _held_elsewhere())

    assert report == "False"
    assert not _held_elsewhere()


def test_a_name_is_looked_up_while_the_guard_is_held(monkeypatch):
    seen = []

    def getaddrinfo(*arguments, **options):
        seen.append(_held_elsewhere())
        raise OSError("no lookup")

    monkeypatch.setattr(client_module.socket, "getaddrinfo", getaddrinfo)

    with pytest.raises(OSError, match="no lookup"):
        Client._connect("hirefire.example", 443, Deadline(5))
    assert seen == [True]


def test_a_tcp_connect_does_not_hold_a_fork_back(monkeypatch):
    seen = []

    class Socket:
        def __init__(self, *arguments):
            pass

        def settimeout(self, seconds):
            pass

        def connect(self, address):
            seen.append(_held_elsewhere())
            raise ConnectionRefusedError("refused")

        def close(self):
            pass

    address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))
    monkeypatch.setattr(client_module.socket, "getaddrinfo", lambda *a, **o: [address])
    monkeypatch.setattr(client_module.socket, "socket", Socket)

    with pytest.raises(ConnectionRefusedError):
        Client.__new__(Client)._open(urlparse("http://hirefire.example"), Deadline(5))
    assert seen == [False]


def test_a_tls_context_is_made_and_a_handshake_done_while_the_guard_is_held(
    monkeypatch,
):
    seen = []

    class Context(ssl.SSLContext):
        def wrap_socket(self, sock, server_hostname=None, **options):
            seen.append(("handshake", _held_elsewhere()))
            return sock

    def tls_context():
        seen.append(("context", _held_elsewhere()))
        return Context(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(Client, "_tls_context", staticmethod(tls_context))
    monkeypatch.setattr(
        Client,
        "_connect",
        staticmethod(lambda *a: SimpleNamespace(settimeout=lambda seconds: None)),
    )

    Client.__new__(Client)._open(urlparse("https://hirefire.example"), Deadline(5))

    assert seen == [("context", True), ("handshake", True)]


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


def test_a_thread_in_fork_guard_does_not_block_other_threads_or_logging():
    entered = threading.Event()
    release = threading.Event()
    other_entered = threading.Event()
    logged = []

    class RecordingHandler(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    logger = logging.getLogger("hirefire-fork-guard-concurrent-test")
    logger.setLevel(logging.INFO)
    handler = RecordingHandler()
    logger.addHandler(handler)
    logger.propagate = False

    def blocker():
        with fork_guard.held():
            entered.set()
            release.wait(_WAIT_S)

    def peer():
        with fork_guard.held():
            safe_log(logger, "info", "concurrent")
            other_entered.set()

    holder = threading.Thread(target=blocker)
    holder.start()
    try:
        assert entered.wait(_WAIT_S)
        worker = threading.Thread(target=peer)
        worker.start()
        assert other_entered.wait(0.5), "sibling thread blocked by fork_guard.held()"
        worker.join(_WAIT_S)
        assert logged == ["concurrent"]
    finally:
        release.set()
        holder.join(_WAIT_S)
        logger.removeHandler(handler)


def test_reentrant_held_does_not_deadlock_while_a_fork_is_waiting():
    entered = threading.Event()
    proceed_nested = threading.Event()
    nested_done = threading.Event()
    release = threading.Event()

    def holder():
        with fork_guard.held():
            entered.set()
            assert proceed_nested.wait(_WAIT_S)
            with fork_guard.held():
                nested_done.set()
            release.wait(_WAIT_S)

    worker = threading.Thread(target=holder)
    worker.start()
    try:
        assert entered.wait(_WAIT_S)
        fork_thread, forked = _fork_from_a_thread()
        time.sleep(0.1)
        assert forked == {}
        proceed_nested.set()
        assert nested_done.wait(0.5), "nested held() deadlocked behind waiting fork"
        assert forked == {}
        release.set()
        fork_thread.join(_WAIT_S)
    finally:
        proceed_nested.set()
        release.set()
        worker.join(_WAIT_S)

    assert forked["report"] == "child fine"


def test_fork_waits_for_all_concurrent_holders():
    entered_a = threading.Event()
    entered_b = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()

    def hold(entered, release):
        with fork_guard.held():
            entered.set()
            release.wait(_WAIT_S)

    thread_a = threading.Thread(target=hold, args=(entered_a, release_a))
    thread_b = threading.Thread(target=hold, args=(entered_b, release_b))
    thread_a.start()
    thread_b.start()
    try:
        assert entered_a.wait(_WAIT_S)
        assert entered_b.wait(0.5)
        fork_thread, forked = _fork_from_a_thread()
        time.sleep(0.1)
        assert forked == {}

        release_a.set()
        thread_a.join(_WAIT_S)
        time.sleep(0.1)
        assert forked == {}

        released_b_at = time.monotonic()
        release_b.set()
        fork_thread.join(_WAIT_S)
    finally:
        release_a.set()
        release_b.set()
        thread_a.join(_WAIT_S)
        thread_b.join(_WAIT_S)

    assert forked["report"] == "child fine"
    assert forked["at"] >= released_b_at


def test_fork_inside_held_on_the_same_thread_does_not_deadlock():
    other_entered = threading.Event()
    release_other = threading.Event()

    def other():
        with fork_guard.held():
            other_entered.set()
            release_other.wait(_WAIT_S)

    def child():
        with fork_guard.held():
            return "child ok"

    peer = threading.Thread(target=other)
    peer.start()
    try:
        assert other_entered.wait(_WAIT_S)
        released_at = [0.0]

        def release_soon():
            time.sleep(0.1)
            released_at[0] = time.monotonic()
            release_other.set()

        releaser = threading.Thread(target=release_soon)
        releaser.start()
        with fork_guard.held():
            report = fork_and_report(child)
            forked_at = time.monotonic()
        releaser.join(_WAIT_S)
    finally:
        release_other.set()
        peer.join(_WAIT_S)

    assert report == "child ok"
    assert forked_at >= released_at[0]
    assert not _held_elsewhere()


def test_new_readers_wait_for_a_waiting_fork_and_resume_after():
    entered = threading.Event()
    release = threading.Event()
    late_entered = threading.Event()

    def first_reader():
        with fork_guard.held():
            entered.set()
            release.wait(_WAIT_S)

    def late_reader():
        with fork_guard.held():
            late_entered.set()

    first = threading.Thread(target=first_reader)
    first.start()
    try:
        assert entered.wait(_WAIT_S)
        fork_thread, forked = _fork_from_a_thread()
        time.sleep(0.1)
        late = threading.Thread(target=late_reader)
        late.start()
        time.sleep(0.1)
        assert not late_entered.is_set()
        release.set()
        fork_thread.join(_WAIT_S)
        late.join(_WAIT_S)
    finally:
        release.set()
        first.join(_WAIT_S)

    assert forked["report"] == "child fine"
    assert late_entered.is_set()
