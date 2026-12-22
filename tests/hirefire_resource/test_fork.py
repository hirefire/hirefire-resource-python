import http.client
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from hirefire_resource import HireFire
from hirefire_resource.client import Client
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.dispatcher.session import Session
from hirefire_resource.middleware import process_request_queue_time
from tests.helpers import (
    HIREFIRE_TOKEN,
    STARTING,
    fake_macro,
    fork_and_report,
    wait_until,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:This process .* is multi-threaded:DeprecationWarning"
)

LOCKS = {
    "hirefire configuration": (
        lambda configuration, dispatcher: HireFire._configuration_lock
    ),
    "configuration": lambda configuration, dispatcher: configuration._mutex,
    "once": lambda configuration, dispatcher: configuration.once._mutex,
    "buffer": lambda configuration, dispatcher: configuration.buffer._mutex,
    "dispatcher": lambda configuration, dispatcher: dispatcher._mutex,
    "session": lambda configuration, dispatcher: dispatcher._session._mutex,
    "client": lambda configuration, dispatcher: dispatcher._session._client._mutex,
    "lease": lambda configuration, dispatcher: dispatcher._session._lease._mutex,
    "lease client": (
        lambda configuration, dispatcher: dispatcher._session._lease._client._mutex
    ),
}


FORK_AFTER_BOOT = """
import logging, os, signal, ssl, sys, time
from hirefire_resource import HireFire

logging.getLogger("hirefire_resource").addHandler(logging.NullHandler())
with HireFire.configure() as config:
    config.dyno("worker", lambda: 1)
time.sleep(float(sys.argv[1]))
read_fd, write_fd = os.pipe()
if os.fork() == 0:
    signal.alarm(5)
    ssl.create_default_context()
    "host".encode("idna")
    os.write(write_fd, b"ready")
    os._exit(0)
os.close(write_fd)
sys.stdout.write(os.read(read_fd, 5).decode())
sys.stdout.flush()
os._exit(0)
"""
FORK_DELAYS = [
    0,
    0.001,
    0.002,
    0.003,
    0.004,
    0.005,
    0.006,
    0.008,
    0.012,
    0.02,
    0.04,
    0.08,
]

needs_waitid = pytest.mark.skipif(
    not hasattr(os, "waitid"), reason="os.waitid is missing on this platform"
)


def answer_of(boot):
    try:
        return boot.communicate(timeout=30)[0]
    except subprocess.TimeoutExpired:
        os.killpg(boot.pid, signal.SIGKILL)
        boot.communicate()
        return ""


def handoff_threads():
    return [
        thread for thread in threading.enumerate() if thread.name == "hirefire-handoff"
    ]


@pytest.fixture
def web_process(monkeypatch, set_HIREFIRE_TOKEN):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.setattr(Session, "TICK", 0.01)
    HireFire.boot()
    assert HireFire.configuration.dispatcher.running()
    return HireFire.configuration.dispatcher


@pytest.fixture
def children():
    read_fd, write_fd = os.pipe()
    pids = []

    def fork():
        pid = os.fork()
        if pid == 0:
            os.close(write_fd)
            os.read(read_fd, 1)
            os._exit(0)
        pids.append(pid)

    def release():
        os.close(write_fd)
        for pid in pids:
            os.waitpid(pid, 0)
        pids.clear()

    yield fork, release
    os.close(read_fd)
    if pids:
        release()


def connected_client():
    client = Client(HireFire.configuration)
    sock = socket.socket()
    connection = http.client.HTTPConnection("127.0.0.1")
    connection.sock = sock
    client._connection = connection
    client._last_used_at = 1.0
    return client, sock.fileno()


def is_open(descriptor):
    try:
        os.fstat(descriptor)
    except OSError:
        return False
    return True


def test_discarding_an_inherited_connection_closes_its_descriptor():
    client, descriptor = connected_client()
    client._owner_pid = os.getpid()

    client.discard_inherited()

    assert client._connection is None
    assert not is_open(descriptor)


def test_a_descriptor_that_cannot_be_closed_does_not_fail_the_discard():
    client, descriptor = connected_client()

    with patch("hirefire_resource.client.os.close", side_effect=OSError):
        client.discard_inherited()

    assert client._connection is None
    os.close(descriptor)


def test_a_connection_of_another_process_is_closed_without_a_shutdown():
    client, descriptor = connected_client()
    client._owner_pid = os.getpid() - 1

    with patch.object(http.client.HTTPConnection, "close") as close:
        client._reset_connection()
        close.assert_not_called()

    assert client._connection is None
    assert not is_open(descriptor)


def test_a_forked_child_closes_the_connections_it_inherits_and_its_parent_keeps_them(
    fake_server, monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", fake_server.url)
    monkeypatch.setenv("DYNO", "worker.1")
    monkeypatch.setattr(Session, "TICK", 0.01)
    with HireFire.configure() as config:
        config.dyno("worker", lambda: 1)
    session = HireFire.configuration.dispatcher._session
    clients = [session._client, session._lease._client]

    def sockets():
        return [client._connection and client._connection.sock for client in clients]

    wait_until(lambda: all(sockets()))
    descriptors = [sock.fileno() for sock in sockets()]

    report = fork_and_report(lambda: [is_open(fd) for fd in descriptors])

    assert report == "[False, False]"
    assert [is_open(descriptor) for descriptor in descriptors] == [True, True]
    served = len(fake_server.requests)
    wait_until(lambda: len(fake_server.requests) > served)
    assert fake_server.accepted == 2


def test_after_fork_in_child_job_only_abandons_inherited_state(set_HIREFIRE_TOKEN):
    configuration = HireFire.configuration
    configuration.buffer.sample("web", "rqt", 7)
    configuration.buffer.sample("worker", "jql", 5)

    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_child()
        start.assert_not_called()

    assert configuration.buffer.flush() == {}
    assert not configuration.dispatcher.running()


def test_after_fork_in_child_web_without_token_does_not_start(monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    _ = HireFire.configuration
    HireFire._handed_over = True

    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_child()
        start.assert_not_called()


def test_after_fork_in_child_starts_when_token_present(monkeypatch, set_HIREFIRE_TOKEN):
    monkeypatch.setenv("DYNO", "web.1")
    _ = HireFire.configuration
    HireFire._handed_over = True

    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_child()
        start.assert_called_once()


def test_after_fork_in_child_does_not_import_celery_macro(monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "tok")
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
        assert "hirefire_resource.macro.celery" not in sys.modules
        assert "celery" not in sys.modules
        monkeypatch.setattr(
            HireFire.configuration, "prefork_web_handoff", lambda: False
        )
        HireFire.after_fork_in_child()
        assert "hirefire_resource.macro.celery" not in sys.modules
        assert "celery" not in sys.modules
    finally:
        sys.modules.update(removed)


def test_after_fork_in_parent_stops_without_flush(monkeypatch, set_HIREFIRE_TOKEN):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.delattr(os, "waitid", raising=False)
    HireFire.boot()
    config = HireFire.configuration
    with patch.object(config, "stop_dispatcher") as mock_stop:
        HireFire.after_fork_in_parent()
        mock_stop.assert_called_once_with(flush=False)

    assert handoff_threads() == []


def test_after_fork_in_parent_is_noop_for_job_only_process(monkeypatch):
    monkeypatch.setenv("DYNO", "worker.1")
    config = HireFire.configuration
    with patch.object(config, "stop_dispatcher") as mock_stop:
        HireFire.after_fork_in_parent()
        mock_stop.assert_not_called()


def test_the_fork_hook_logs_a_failure_and_does_not_raise(caplog):
    with patch.object(
        HireFire.configuration, "unlock_after_fork", side_effect=RuntimeError("boom")
    ):
        HireFire.after_fork_in_child()

    assert "[HireFire] After-fork restart failed: RuntimeError: boom" in caplog.text


def test_after_fork_in_child_logs_start_failure(
    monkeypatch, set_HIREFIRE_TOKEN, caplog
):
    monkeypatch.setenv("DYNO", "web.1")
    _ = HireFire.configuration
    HireFire._handed_over = True
    with patch.object(Dispatcher, "start", side_effect=RuntimeError("spawn failed")):
        HireFire.after_fork_in_child()
    assert "After-fork restart failed" in caplog.text
    assert "spawn failed" in caplog.text


def test_after_fork_in_parent_is_noop_for_a_web_process_that_has_served_a_request(
    monkeypatch,
):
    monkeypatch.setenv("DYNO", "web.1")
    config = HireFire.configuration
    config.mark_http_active()
    with patch.object(config, "stop_dispatcher") as mock_stop:
        HireFire.after_fork_in_parent()
        mock_stop.assert_not_called()

    assert handoff_threads() == []


def test_after_fork_in_parent_logs_stop_failure(monkeypatch, caplog):
    monkeypatch.setenv("DYNO", "web.1")
    config = HireFire.configuration
    HireFire._handed_over = True
    with patch.object(
        config, "stop_dispatcher", side_effect=RuntimeError("stop failed")
    ):
        HireFire.after_fork_in_parent()
    assert (
        "[HireFire] After-fork parent stop failed: RuntimeError: stop failed"
        in caplog.text
    )
    assert "stop failed" in caplog.text


def test_install_fork_hooks_is_idempotent(monkeypatch):
    registered = []
    monkeypatch.setattr(HireFire, "_fork_hooks_installed", False)
    monkeypatch.setattr(
        os, "register_at_fork", lambda **hooks: registered.append(hooks)
    )

    HireFire.install_fork_hooks()
    HireFire.install_fork_hooks()

    assert HireFire._fork_hooks_installed is True
    assert len(registered) == 1


def test_no_fork_hook_is_installed_where_the_platform_has_none(monkeypatch):
    monkeypatch.setattr(HireFire, "_fork_hooks_installed", False)
    monkeypatch.delattr(os, "register_at_fork")

    HireFire.install_fork_hooks()

    assert not HireFire._fork_hooks_installed


def test_real_fork_restarts_child_and_stops_parent(monkeypatch, set_HIREFIRE_TOKEN):
    assert Session.PREFORK_WAIT == 1
    monkeypatch.setenv("DYNO", "web.1")
    HireFire.boot()
    assert HireFire.configuration.dispatcher.running()

    report = fork_and_report(HireFire.configuration.dispatcher.running)

    assert report == "True"
    assert not HireFire.configuration.dispatcher.running()


@pytest.mark.parametrize("dyno, first_pass_after", [("worker.1", 0), ("web.1", 1)])
def test_a_child_forked_while_the_first_request_opens_can_open_tls_itself(
    dyno, first_pass_after
):
    assert Session.PREFORK_WAIT == 1
    boots = [
        subprocess.Popen(
            [
                sys.executable,
                "-W",
                "ignore",
                "-c",
                FORK_AFTER_BOOT,
                str(first_pass_after + delay),
            ],
            env={
                **os.environ,
                "HIREFIRE_TOKEN": HIREFIRE_TOKEN,
                "HIREFIRE_DATA_URL": "https://127.0.0.1:9",
                "DYNO": dyno,
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        for delay in FORK_DELAYS
    ]

    answers = [answer_of(boot) for boot in boots]

    assert answers == ["ready"] * len(FORK_DELAYS)


def test_real_fork_keeps_job_only_parent_running(monkeypatch, set_HIREFIRE_TOKEN):
    monkeypatch.setenv("DYNO", "worker.1")
    HireFire.boot()
    assert HireFire.configuration.dispatcher.running()
    HireFire.configuration.buffer.sample("worker", "jql", 9)

    def child():
        dispatcher = HireFire.configuration.dispatcher
        return [
            dispatcher.running(),
            HireFire.configuration.buffer.flush(),
            dispatcher.stop(),
        ]

    assert fork_and_report(child) == "[False, {}, False]"
    assert HireFire.configuration.dispatcher.running()


def test_a_worker_that_boots_after_a_fork_reports_from_the_child(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "worker.1")
    HireFire.boot()

    def child():
        before = HireFire.configuration.dispatcher.running()
        HireFire.boot()
        return [before, HireFire.configuration.dispatcher.running()]

    assert fork_and_report(child) == "[False, True]"
    assert HireFire.configuration.dispatcher.running()


@pytest.mark.parametrize("name", LOCKS)
def test_a_forked_child_starts_although_another_thread_held_a_lock_at_the_fork(
    name, monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "worker.1")
    HireFire.boot()
    configuration = HireFire.configuration
    lock = LOCKS[name](configuration, configuration.dispatcher)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with lock:
            held.set()
            release.wait(10)

    def child():
        assert HireFire.configuration is configuration
        configuration.buffer.sample("worker", "jql", 1)
        dispatcher = configuration.dispatcher
        return [dispatcher.start(), dispatcher.running(), dispatcher.stop(flush=False)]

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    try:
        report = fork_and_report(child)
    finally:
        release.set()
        holder.join(5)

    assert report == "[True, True, True]"


def test_a_child_forked_while_its_parent_stops_starts_its_dispatcher(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    HireFire.boot()
    dispatcher = HireFire.configuration.dispatcher
    in_flush = threading.Event()
    release = threading.Event()

    def flush(_session):
        in_flush.set()
        release.wait(10)

    monkeypatch.setattr(Session, "flush", flush)
    stopper = threading.Thread(target=dispatcher.stop)
    stopper.start()
    assert in_flush.wait(5)
    try:
        report = fork_and_report(HireFire.configuration.dispatcher.running)
    finally:
        release.set()
        stopper.join(5)

    assert report == "True"


@needs_waitid
def test_a_web_process_that_forks_a_helper_reports_again_once_the_helper_is_gone(
    web_process,
):
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)

    wait_until(web_process.running)
    wait_until(lambda: not handoff_threads())


@needs_waitid
def test_a_web_process_that_handed_over_stays_stopped_while_its_child_lives(
    web_process, children
):
    fork, release = children
    fork()
    fork()
    time.sleep(0.1)
    assert not web_process.running()
    assert len(handoff_threads()) == 1

    release()

    wait_until(web_process.running)


@needs_waitid
def test_a_web_process_without_a_token_starts_no_watch_when_it_forks(
    monkeypatch, children
):
    monkeypatch.setenv("DYNO", "web.1")
    fork, release = children

    fork()
    watching = handoff_threads()
    release()

    assert watching == []
    assert not HireFire._handed_over


@needs_waitid
def test_a_child_that_has_exited_and_was_not_waited_for_keeps_its_parent_stopped(
    web_process,
):
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    time.sleep(0.1)
    assert not web_process.running()

    os.waitpid(pid, 0)

    wait_until(web_process.running)


def test_a_web_process_that_has_served_a_request_keeps_reporting_when_it_forks_and_its_child_reports_nothing(
    web_process,
):
    process_request_queue_time(str(int(time.time() * 1000) - 5))

    report = fork_and_report(HireFire.configuration.dispatcher.running)

    assert report == "False"
    assert web_process.running()
    assert handoff_threads() == []


@needs_waitid
def test_a_reset_after_a_handover_is_not_undone_when_the_child_is_gone(
    web_process, caplog
):
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    HireFire.reset()
    os.waitpid(pid, 0)

    wait_until(lambda: not handoff_threads())
    assert not HireFire.configuration.dispatcher.running()
    assert not web_process.running()
    assert "After-fork resume failed" not in caplog.text


@needs_waitid
def test_a_parent_that_started_again_on_its_own_is_left_alone(web_process, children):
    fork, _ = children
    fork()
    assert not web_process.running()

    assert web_process.start()

    wait_until(lambda: not handoff_threads())
    assert web_process.running()


@needs_waitid
def test_a_forked_child_does_not_keep_waiting_for_the_children_its_parent_waited_for(
    web_process, children
):
    fork, _ = children
    fork()
    assert len(handoff_threads()) == 1

    def child():
        waiting = HireFire._handed_over
        os.waitid = lambda *_args: None
        HireFire.after_fork_in_parent()
        return [waiting, len(handoff_threads())]

    assert fork_and_report(child) == "[False, 1]"


def test_a_failure_while_a_parent_waits_for_its_children_is_logged_and_a_later_fork_is_watched_again(
    monkeypatch, set_HIREFIRE_TOKEN, caplog
):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.setattr(Session, "TICK", 0.01)
    HireFire.boot()

    def boom(*_arguments):
        raise RuntimeError("waitid boom")

    def no_children(*_arguments):
        raise ChildProcessError()

    monkeypatch.setattr(os, "waitid", boom, raising=False)
    monkeypatch.setattr(os, "P_ALL", 0, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 32, raising=False)
    HireFire.after_fork_in_parent()
    wait_until(
        lambda: "[HireFire] After-fork resume failed: RuntimeError: waitid boom"
        in caplog.text
    )
    wait_until(lambda: not handoff_threads())

    monkeypatch.setattr(os, "waitid", no_children, raising=False)
    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_parent()
        wait_until(lambda: not handoff_threads())
        start.assert_called_once()


def test_a_forked_child_replaces_the_handover_lock_another_thread_held():
    held = HireFire._handoff_lock
    held.acquire()
    try:
        HireFire.after_fork_in_child()

        assert HireFire._handoff_lock is not held
    finally:
        held.release()


def test_a_parent_that_waits_for_its_children_looks_once_per_tick_on_a_daemon_thread(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.setattr(Session, "TICK", 0.05)
    HireFire.boot()
    looks = []

    def two_looks_with_a_child_then_none(*_arguments):
        looks.append(time.monotonic())
        if len(looks) > 2:
            raise ChildProcessError()

    monkeypatch.setattr(os, "waitid", two_looks_with_a_child_then_none, raising=False)
    monkeypatch.setattr(os, "P_ALL", 0, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 32, raising=False)

    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_parent()
        watch = handoff_threads()
        wait_until(lambda: not handoff_threads())
        start.assert_called_once()

    assert [thread.daemon for thread in watch] == [True]
    assert looks[2] - looks[0] >= 0.09


def fork_below(depth, report):
    if depth:
        return fork_below(depth - 1, report)
    return fork_and_report(report)


def fork_from_module(name, report, depth=0):
    namespace = {"__name__": name, "fork_below": fork_below, "depth": depth}
    exec("def fork(report):\n    return fork_below(depth, report)\n", namespace)
    return namespace["fork"](report)


def call_from_module(name, action):
    namespace = {"__name__": name, "action": action}
    exec("def run():\n    return action()\n", namespace)
    return namespace["run"]()


@pytest.mark.parametrize("module", ["rq.worker", "billiard.popen_fork"])
def test_boot_and_configure_inside_a_job_fork_do_not_start_the_dispatcher(
    set_HIREFIRE_TOKEN, module
):
    call_from_module(module, HireFire.boot)
    assert not HireFire.configuration.dispatcher.running()

    def configure_dyno():
        with HireFire.configure() as configuration:
            configuration.dyno("worker", lambda: 1)

    call_from_module(module, configure_dyno)
    assert not HireFire.configuration.dispatcher.running()


@pytest.mark.parametrize(
    "module",
    [
        "rq",
        "rq.cli.helpers",
        "rq.cli.workers",
        "rq.utils",
        "rq.cron",
        "rqueue",
        "billiards.pool",
        "app.rq.worker",
    ],
)
def test_boot_from_a_module_that_only_resembles_a_job_forker_starts_the_dispatcher(
    set_HIREFIRE_TOKEN, module
):
    call_from_module(module, HireFire.boot)
    assert HireFire.configuration.dispatcher.running()


@pytest.mark.parametrize("module", ["rq.worker", "billiard.popen_fork"])
def test_a_fork_that_rq_or_a_celery_pool_makes_is_no_handover(web_process, module):
    session = web_process._session

    report = fork_from_module(module, HireFire.configuration.dispatcher.running)

    assert report == "False"
    assert web_process.running()
    assert web_process._session is session
    assert handoff_threads() == []


def test_a_fork_far_below_a_frame_of_rq_is_still_no_handover(web_process):
    report = fork_from_module(
        "rq.worker", HireFire.configuration.dispatcher.running, depth=64
    )

    assert report == "False"
    assert web_process.running()


@pytest.mark.parametrize(
    "module",
    [
        "rq",
        "rq.cli.helpers",
        "rq.cli.workers",
        "rq.utils",
        "rq.cron",
        "rqueue",
        "billiards.pool",
        "app.rq.worker",
    ],
)
def test_a_fork_from_a_module_that_only_resembles_a_job_forker_is_a_handover(
    web_process, module
):
    session = web_process._session

    report = fork_from_module(module, HireFire.configuration.dispatcher.running)

    assert report == "True"
    assert web_process._session is not session


def test_a_forked_child_that_configures_logging_with_dict_config_keeps_hirefire_lines():
    config = {
        "version": 1,
        "formatters": {"host": {"format": "host %(levelname)s %(name)s %(message)s"}},
        "handlers": {
            "console": {"class": "logging.StreamHandler", "formatter": "host"}
        },
        "root": {"level": "INFO", "handlers": ["console"]},
    }
    script = (
        "import logging, logging.config, os, sys\n"
        "from hirefire_resource import HireFire\n"
        "with HireFire.configure() as configuration:\n"
        "    configuration.dyno('worker', lambda: 1)\n"
        "assert 'hirefire_resource' not in logging.Logger.manager.loggerDict\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        f"    logging.config.dictConfig({config!r})\n"
        f"    HireFire.configuration.token = {HIREFIRE_TOKEN!r}\n"
        "    HireFire.boot()\n"
        "    sys.stderr.flush()\n"
        "    os._exit(0)\n"
        "_, status = os.waitpid(pid, 0)\n"
        "assert os.waitstatus_to_exitcode(status) == 0\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HIREFIRE_TOKEN", "DYNO")
    }
    env["HIREFIRE_DATA_URL"] = "http://127.0.0.1:9"
    env["DYNO"] = "worker.1"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert f"host INFO hirefire_resource {STARTING}" in result.stderr.splitlines()


def test_after_fork_in_child_reinitializes_imported_macros_when_unconfigured(
    load_macros,
):
    assert HireFire._configuration is None
    called = []
    load_macros(celery=fake_macro(reinit_after_fork=lambda: called.append("celery")))

    with patch("hirefire_resource.hirefire.logging.getLogger") as get_logger:
        HireFire.after_fork_in_child()
        get_logger.assert_not_called()

    assert called == ["celery"]
    assert HireFire._configuration is None


def test_after_fork_in_child_logs_macro_reinit_error_when_unconfigured(
    load_macros, caplog
):
    assert HireFire._configuration is None

    def broken_reinit():
        raise RuntimeError("reinit boom")

    load_macros(celery=fake_macro(reinit_after_fork=broken_reinit))

    HireFire.after_fork_in_child()

    assert HireFire._configuration is None
    assert (
        'reinit_after_fork for "celery" raised RuntimeError: reinit boom' in caplog.text
    )


def test_after_fork_in_parent_is_noop_in_one_off_dyno_even_with_render_web_role(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "run.1")
    monkeypatch.setenv("RENDER_SERVICE_TYPE", "web")
    assert HireFire._configuration is None

    HireFire.after_fork_in_parent()

    assert HireFire._configuration is None
    assert not HireFire._handed_over
    assert handoff_threads() == []

    config = HireFire.configuration
    with patch.object(config, "stop_dispatcher") as mock_stop:
        HireFire.after_fork_in_parent()
        mock_stop.assert_not_called()

    assert not HireFire._handed_over
    assert handoff_threads() == []


def test_after_fork_in_child_does_not_start_in_one_off_dyno_even_with_render_web_role(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "run.1")
    monkeypatch.setenv("RENDER_SERVICE_TYPE", "web")
    assert HireFire._configuration is None

    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_child()
        start.assert_not_called()
    assert HireFire._configuration is None

    config = HireFire.configuration
    config.buffer.sample("web", "rqt", 5)
    with patch.object(Dispatcher, "start") as start:
        HireFire.after_fork_in_child()
        start.assert_not_called()
    assert config.buffer.flush() == {}


def test_unbooted_web_process_fork_does_not_allocate_or_start_in_parent_or_child(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    assert HireFire._configuration is None

    report = fork_and_report(lambda: HireFire._configuration is None)

    assert report == "True"
    assert HireFire._configuration is None
    assert not HireFire._handed_over
    assert handoff_threads() == []


def test_fork_after_reset_does_not_resurrect_dispatcher_or_handoff(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    HireFire.boot()
    HireFire.reset()
    assert HireFire._configuration is None

    report = fork_and_report(lambda: HireFire._configuration is None)

    assert report == "True"
    assert HireFire._configuration is None
    assert not HireFire._handed_over
    assert handoff_threads() == []


def test_fork_after_stop_dispatcher_does_not_resurrect_dispatcher_or_handoff(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    HireFire.boot()
    HireFire.configuration.stop_dispatcher(flush=False)
    assert not HireFire.configuration.dispatcher.running()

    report = fork_and_report(HireFire.configuration.dispatcher.running)

    assert report == "False"
    assert not HireFire.configuration.dispatcher.running()
    assert not HireFire._handed_over
    assert handoff_threads() == []


def test_multi_worker_prefork_starts_every_worker_and_attaches_macros(
    monkeypatch, set_HIREFIRE_TOKEN, load_macros, children
):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.setattr(Session, "TICK", 0.01)
    attached = []
    load_macros(celery=fake_macro(attach=lambda: attached.append("celery")))
    HireFire.boot()
    assert attached == ["celery"]
    attached.clear()

    first_report = fork_and_report(
        lambda: [HireFire.configuration.dispatcher.running(), list(attached)]
    )
    assert first_report == "[True, ['celery']]"

    fork_keeper, release = children
    fork_keeper()
    assert not HireFire.configuration.dispatcher.running()
    assert HireFire.configuration.dispatcher._session is None
    assert HireFire._handed_over is True

    second_report = fork_and_report(
        lambda: [
            HireFire.configuration.dispatcher.running(),
            list(attached),
            HireFire._handed_over,
        ]
    )
    assert second_report == "[True, ['celery'], False]"
    assert not HireFire.configuration.dispatcher.running()
    release()


def test_multi_worker_prefork_without_waitid_starts_second_worker(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", "web.1")
    monkeypatch.delattr(os, "waitid", raising=False)
    HireFire.boot()

    assert fork_and_report(HireFire.configuration.dispatcher.running) == "True"
    assert not HireFire.configuration.dispatcher.running()
    assert handoff_threads() == []

    assert fork_and_report(HireFire.configuration.dispatcher.running) == "True"
    assert not HireFire.configuration.dispatcher.running()
    assert handoff_threads() == []
