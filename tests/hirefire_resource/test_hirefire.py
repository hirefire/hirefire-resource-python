import logging
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hirefire_resource import HireFire, host
from hirefire_resource.configuration import Configuration
from hirefire_resource.dispatcher import Dispatcher
from tests.helpers import fake_macro


def test_default_configuration():
    assert isinstance(HireFire.configuration, Configuration)


def test_configure_yields_configuration():
    with HireFire.configure() as config:
        configuration = config
    assert configuration is HireFire.configuration


def test_configure_starts_dispatcher_when_token_is_set(set_HIREFIRE_TOKEN):
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure():
            pass
        mock_start.assert_called_once()


def test_boot_is_configure_with_empty_callable(set_HIREFIRE_TOKEN):
    with patch.object(Dispatcher, "start") as mock_start:
        assert HireFire.boot() is HireFire.configuration
        mock_start.assert_called_once()


def test_configure_does_not_start_dispatcher_without_token():
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure():
            pass
        mock_start.assert_not_called()


def test_configure_does_not_start_dispatcher_with_empty_token(monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "")
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure():
            pass
        mock_start.assert_not_called()


def test_configure_does_not_start_dispatcher_when_token_is_forced_empty(
    monkeypatch,
):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.token = ""
        mock_start.assert_not_called()


def test_a_reset_leaves_the_level_of_the_logger_as_the_host_set_it(caplog):
    caplog.set_level(logging.WARNING, logger="hirefire_resource")

    HireFire.reset()

    assert logging.getLogger("hirefire_resource").level == logging.WARNING
    assert logging.getLogger("hirefire_resource").handlers == []


def test_a_reset_releases_the_macros_after_the_dispatcher_stopped(load_macros):
    calls = []
    load_macros(celery=fake_macro(release=lambda: calls.append("release")))
    dispatcher = HireFire.configuration.dispatcher

    with patch.object(
        dispatcher, "stop", side_effect=lambda **options: calls.append("stop")
    ):
        HireFire.reset()

    assert calls == ["stop", "release"]


def test_reset_stops_dispatcher_and_replaces_configuration():
    configuration = HireFire.configuration
    dispatcher = configuration.dispatcher

    with patch.object(dispatcher, "stop") as mock_stop:
        HireFire.reset()
        mock_stop.assert_called_once()

    assert HireFire._configuration is None
    assert HireFire.configuration is not configuration


def test_reset_clears_handoff_watch_and_ignores_stale_watch_thread():
    stale_watch = SimpleNamespace(name="stale")
    HireFire._handed_over = True
    HireFire._handoff_watch = stale_watch

    HireFire.reset()

    assert HireFire._handed_over is False
    assert HireFire._handoff_watch is None
    assert HireFire._handoff_settled() is True


def test_reset_logs_macro_release_error_without_allocating_a_new_configuration(
    load_macros, caplog
):
    _ = HireFire.configuration

    def broken_release():
        raise RuntimeError("release boom")

    load_macros(celery=fake_macro(release=broken_release))
    HireFire.reset()

    assert HireFire._configuration is None
    assert 'release for "celery" raised RuntimeError: release boom' in caplog.text


def test_reset_with_no_configuration_logs_macro_release_error_without_allocating_one(
    load_macros, caplog
):
    assert HireFire._configuration is None

    def broken_release():
        raise RuntimeError("release boom")

    load_macros(celery=fake_macro(release=broken_release))
    HireFire.reset()

    assert HireFire._configuration is None
    assert 'release for "celery" raised RuntimeError: release boom' in caplog.text


def test_reset_racing_handoff_settle_does_not_recreate_or_leave_a_running_dispatcher(
    set_HIREFIRE_TOKEN, monkeypatch
):
    from tests.dispatcher_helpers import answer, ingest

    monkeypatch.setenv("DYNO", "web.1")
    previous = HireFire.configuration
    in_check = threading.Event()
    release_check = threading.Event()

    def slow_children_left():
        in_check.set()
        release_check.wait(5)
        return False

    monkeypatch.setattr(HireFire, "_children_left", staticmethod(slow_children_left))

    with ingest(lambda _body: answer()):
        HireFire._handed_over = True
        watch = threading.Thread(target=HireFire._handoff_settled)
        HireFire._handoff_watch = watch
        watch.start()
        assert in_check.wait(5)

        resetter = threading.Thread(target=HireFire.reset)
        resetter.start()
        release_check.set()
        watch.join(5)
        resetter.join(5)

    assert HireFire._configuration is None
    assert not previous.dispatcher.running()


def test_reset_closes_previous_requests_so_event_loop_ticks_stop():
    class FakeLoop:
        def __init__(self):
            self.scheduled = []

        def is_closed(self):
            return False

        def is_running(self):
            return True

        def call_later(self, delay, callback, *args):
            self.scheduled.append((delay, callback, args))

    loop = FakeLoop()
    previous = HireFire.configuration
    previous.requests.attend(loop)
    assert len(loop.scheduled) == 1

    HireFire.reset()

    _delay, callback, args = loop.scheduled[0]
    callback(*args)
    assert len(loop.scheduled) == 1
    assert previous.requests.open_until() is None


def test_boot_without_token_does_not_start_dispatcher():
    with patch.object(Dispatcher, "start") as mock_start:
        HireFire.boot()
        mock_start.assert_not_called()


def test_configure_token_assignment_starts_dispatcher():
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.token = "inline-token"
            config.dyno("worker", lambda: 1)
        mock_start.assert_called_once()


@pytest.mark.parametrize("dyno", ["run.4821", "release.7310", "RUN.1"])
def test_configure_does_not_start_the_dispatcher_in_a_one_off_dyno(
    dyno, monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", dyno)

    with patch.object(Dispatcher, "start") as start:
        with HireFire.configure() as config:
            config.dyno(dyno, lambda: 1)
        HireFire.boot()
        start.assert_not_called()


def test_boot_attaches_the_macro_of_every_loaded_job_library(
    set_HIREFIRE_TOKEN, load_macros
):
    attached = []
    load_macros(celery=fake_macro(attach=lambda: attached.append("celery")))

    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    assert attached == ["celery"]


def test_boot_in_a_one_off_dyno_attaches_the_macros_and_starts_nothing(
    monkeypatch, set_HIREFIRE_TOKEN, load_macros
):
    monkeypatch.setenv("DYNO", "run.4821")
    attached = []
    load_macros(celery=fake_macro(attach=lambda: attached.append("celery")))

    with patch.object(Dispatcher, "start") as start:
        HireFire.boot()

    assert attached == ["celery"]
    start.assert_not_called()


def test_boot_without_a_token_attaches_nothing(load_macros):
    attached = []
    load_macros(celery=fake_macro(attach=lambda: attached.append("celery")))

    HireFire.boot()

    assert attached == []


def test_configure_does_not_start_in_a_one_off_dyno_that_carries_an_app_wide_service_name(
    monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web")
    monkeypatch.setenv("DYNO", "run.4821")

    with patch.object(Dispatcher, "start") as start:
        HireFire.boot()
        start.assert_not_called()


@pytest.mark.parametrize("dyno", ["web.1", "worker.3", "scheduler.5512", "runner.1"])
def test_configure_starts_the_dispatcher_in_every_other_dyno(
    dyno, monkeypatch, set_HIREFIRE_TOKEN
):
    monkeypatch.setenv("DYNO", dyno)

    with patch.object(Dispatcher, "start") as start:
        HireFire.boot()
        start.assert_called_once()


def test_boot_in_a_uwsgi_parent_starts_nothing_and_warns_once(
    monkeypatch, set_HIREFIRE_TOKEN, caplog
):
    monkeypatch.setattr(host, "uwsgi", SimpleNamespace(worker_id=lambda: 0))

    with patch.object(Dispatcher, "start") as start:
        HireFire.boot()
        HireFire.boot()
        start.assert_not_called()

    assert caplog.text.count("Run uWSGI with --lazy-apps") == 1
    assert caplog.records[0].levelname == "WARNING"


def test_boot_in_a_uwsgi_worker_starts_the_dispatcher(
    monkeypatch, set_HIREFIRE_TOKEN, caplog
):
    monkeypatch.setattr(host, "uwsgi", SimpleNamespace(worker_id=lambda: 2))

    with patch.object(Dispatcher, "start") as start:
        HireFire.boot()
        start.assert_called_once()

    assert "uWSGI" not in caplog.text


def test_a_uwsgi_parent_without_a_token_is_not_warned(monkeypatch, caplog):
    monkeypatch.setattr(host, "uwsgi", SimpleNamespace(worker_id=lambda: 0))

    HireFire.boot()

    assert "uWSGI" not in caplog.text
