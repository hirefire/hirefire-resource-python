import logging
import os

import pytest

from hirefire_resource.buffer import Buffer
from hirefire_resource.configuration import (
    Configuration,
    DuplicateDynoError,
    MissingSamplerError,
)
from hirefire_resource.dispatcher import Dispatcher


@pytest.fixture
def config():
    return Configuration()


def test_the_default_logger_is_the_logger_of_the_package_as_the_host_left_it(caplog):
    logger = logging.getLogger("hirefire_resource")
    caplog.set_level(logging.ERROR, logger=logger.name)
    handlers = list(logger.handlers)

    config = Configuration()

    assert config.logger is logger
    assert logger.level == logging.ERROR
    assert logger.handlers == handlers
    assert logger.propagate is True


def test_can_set_logger(config):
    custom_logger = logging.getLogger("custom")
    config.logger = custom_logger
    assert config.logger is custom_logger


def test_job_queues_default_to_empty(config):
    assert not config.job_queues.any()


def test_dyno_bare_web_is_noop(config):
    config.dyno("web")
    config.dyno("Web")
    assert not config.rqt_enabled()
    assert not config.job_queues.any()


def test_dyno_bare_web_warns_once(config, caplog):
    config.dyno("web")
    config.dyno("Web")
    assert caplog.text.count('config.dyno("web") is deprecated') == 1
    assert "You can remove" in caplog.text
    assert "does nothing" in caplog.text


def test_dyno_with_a_callable_configures_a_job_queue(config):
    config.dyno("worker", lambda: 1.23)
    config.dyno("mailer", lambda: 2.46)
    workers = list(config.job_queues)
    assert len(workers) == 2
    assert workers[0].name == "worker"
    assert workers[0].sample() == 1.23
    assert workers[1].name == "mailer"
    assert workers[1].sample() == 2.46


def test_dyno_without_callable_raises_for_a_non_web_name(config):
    with pytest.raises(MissingSamplerError) as exc:
        config.dyno("worker")
    message = str(exc.value).lower()
    assert str(exc.value).startswith(
        'config.dyno("worker") could not be resolved: it needs a sampler '
    )
    assert "tracking" not in message
    assert "service" not in message


def test_dyno_rejects_non_callable_sampler_without_reserving_name(config):
    with pytest.raises(TypeError, match="Invalid sampler 1 for config.dyno"):
        config.dyno("worker", 1)
    config.dyno("worker", lambda: 1)
    assert list(config.job_queues)[0].name == "worker"


def test_dyno_rejects_tracking_keyword(config):
    with pytest.raises(TypeError):
        config.dyno("web", tracking="cpu")  # type: ignore[call-arg]


def test_bare_web_then_job_queue_under_web(config):
    config.dyno("web")
    config.dyno("web", lambda: 1)
    assert config.job_queues.any()


def test_duplicate_name_guard_is_case_insensitive(config):
    config.dyno("worker", lambda: 1)
    with pytest.raises(DuplicateDynoError) as raised:
        config.dyno("Worker", lambda: 2)

    assert str(raised.value) == (
        'Duplicate declaration for "Worker". Each dyno name takes one sampler.'
    )


def test_rejected_registration_does_not_reserve_name(config):
    with pytest.raises(MissingSamplerError):
        config.dyno("worker")
    config.dyno("worker", lambda: 1)
    assert list(config.job_queues)[0].name == "worker"


@pytest.mark.parametrize("name, shown", [(None, "None"), ("", '""'), ("   ", '"   "')])
def test_an_empty_name_raises_and_shows_the_argument_as_it_was_passed(
    config, name, shown
):
    with pytest.raises(ValueError) as raised:
        config.dyno(name, lambda: 1)

    assert str(raised.value) == (
        f"config.dyno requires a dyno name as its first argument (got {shown})."
    )


@pytest.mark.parametrize("sampler, shown", [(5, "5"), ("count", '"count"')])
def test_a_sampler_that_cannot_be_called_raises_and_shows_it(config, sampler, shown):
    with pytest.raises(TypeError) as raised:
        config.dyno("worker", sampler)

    assert str(raised.value) == (
        f"Invalid sampler {shown} for config.dyno. "
        "Pass a callable for job-queue metrics."
    )


def test_dyno_accepts_hyphenated_name(config):
    config.dyno("worker-latency", lambda: 1.5)
    config.dyno("worker-size", lambda: 2)
    names = [queue.name for queue in config.job_queues]
    assert names == ["worker-latency", "worker-size"]
    assert config.job_queues.find_by_name("worker-latency").sample() == 1.5


def test_dyno_rejects_name_over_max_bytes(config):
    with pytest.raises(ValueError):
        config.dyno("w" * 129)


def test_dyno_name_limit_counts_utf8_bytes(config):
    accepted = "é" * 64
    too_long = "é" * 65

    config.dyno(accepted, lambda: 1)
    assert list(config.job_queues)[0].name == accepted
    with pytest.raises(ValueError, match="128"):
        config.dyno(too_long, lambda: 1)


def test_dyno_strips_name_whitespace(config):
    config.dyno("  worker  ", lambda: 1)
    assert list(config.job_queues)[0].name == "worker"


def test_token_defaults_to_env(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    assert config.token == "from-env"


def test_token_can_be_overridden(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    config.token = "from-code"
    assert config.token == "from-code"


@pytest.mark.parametrize("raw", ["", "   "])
def test_token_empty_env_is_treated_as_absent(config, monkeypatch, raw):
    monkeypatch.setenv("HIREFIRE_TOKEN", raw)
    assert config.token is None


def test_token_empty_string_is_treated_as_absent(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    config.token = ""
    assert config.token is None


def test_token_none_falls_back_to_env(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    config.token = "override"
    config.token = None
    assert config.token == "from-env"


def test_token_strips_surrounding_whitespace(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "  abc  ")
    assert config.token == "abc"
    config.token = "  def  \n"
    assert config.token == "def"


def test_token_whitespace_only_is_treated_as_absent(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "from-env")
    config.token = "  \t  "
    assert config.token is None


def test_soft_identity_re_resolves(config, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    assert config.soft_identity() == "web"
    monkeypatch.setenv("DYNO", "worker.1")
    assert config.soft_identity() == "worker"


def test_soft_identity_over_max_bytes_disables_http_and_cpu_and_warns_once(
    config, monkeypatch, caplog
):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "w" * 129)
    assert config.soft_identity() is None
    assert "exceeds 128 bytes" in caplog.text
    assert config.http_source() is None
    assert config.active_cpu_sources() == []
    config.http_source()
    config.active_cpu_sources()
    assert caplog.text.count("exceeds 128 bytes") == 1


def test_soft_identity_with_lone_surrogate_is_treated_as_unresolved(
    config, monkeypatch
):
    monkeypatch.setattr(os, "environ", {"HIREFIRE_SERVICE_NAME": "web\ud800"})

    assert config.soft_identity() is None
    assert config.http_source() is None
    assert config.active_cpu_sources() == []


def test_rqt_enabled_for_heroku_web_process_without_explicit_web(config, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    assert config.rqt_enabled()


def test_rqt_enabled_for_render_web_service_type(config, monkeypatch):
    monkeypatch.setenv("RENDER_SERVICE_NAME", "api")
    monkeypatch.setenv("RENDER_SERVICE_TYPE", "web")
    assert config.rqt_enabled()


def test_rqt_not_enabled_by_explicit_service_name_web_on_worker_dyno(
    config, monkeypatch
):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web")
    monkeypatch.setenv("DYNO", "worker.1")
    assert not config.rqt_enabled()


def test_rqt_enabled_after_middleware_marks_http_active(config, monkeypatch):
    monkeypatch.setenv("DYNO", "worker.1")
    config.mark_http_active()
    assert config.rqt_enabled()
    assert config.http_name() == "worker"


def test_no_http_source_when_identity_is_unresolved(config):
    config.mark_http_active()
    assert config.rqt_enabled()
    assert config.http_name() is None
    assert config.http_source() is None


def test_http_source_rebuilds_when_identity_name_changes(config, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    first = config.http_source()
    assert first is not None
    assert first.name == "web"
    monkeypatch.setenv("DYNO", "api.1")
    second = config.http_source()
    assert second is not None
    assert second.name == "api"
    assert second is not first


def test_http_source_rebuilds_when_identity_casing_changes(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web")
    first = config.http_source()
    assert first is not None
    assert first.name == "web"
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "Web")
    second = config.http_source()
    assert second is not None
    assert second.name == "Web"
    assert second is not first


def test_always_on_cpu_when_identity_resolves(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "clock")
    sources = config.active_cpu_sources()
    assert len(sources) == 1
    assert sources[0].name == "clock"


def test_active_cpu_sources_rebuilds_when_identity_casing_changes(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web")
    [first] = config.active_cpu_sources()
    assert first.name == "web"
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "Web")
    [second] = config.active_cpu_sources()
    assert second.name == "Web"
    assert second is not first


def test_cpu_disabled_when_identity_unresolved(config, caplog):
    assert config.active_cpu_sources() == []
    assert "CPU metrics disabled" in caplog.text


def test_reset_after_fork_clears_always_on_sources(config, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    assert config.http_source() is not None
    assert config.active_cpu_sources()
    config.reset_after_fork()
    assert config._always_on_http is None
    assert config._always_on_cpu is None


def test_reset_after_fork_forgets_the_requests_of_the_parent(config):
    config.requests.start(1)
    assert config.requests.open_until() is not None

    config.reset_after_fork()

    assert config.requests.open_until() is None


def test_buffer_and_dispatcher_lazy(config):
    assert isinstance(config.buffer, Buffer)
    assert isinstance(config.dispatcher, Dispatcher)
    assert config.dispatcher is config.dispatcher


def test_stop_dispatcher_stops_memoized_dispatcher(config, monkeypatch):
    dispatcher = config.dispatcher
    called = {}

    def stop(*, flush=True):
        called["flush"] = flush
        return True

    monkeypatch.setattr(dispatcher, "stop", stop)
    config.stop_dispatcher(flush=False)
    assert called["flush"] is False


def test_canonical_name_preserves_first_seen_casing(config):
    config.dyno("Web", lambda: 1)
    assert config.job_queues.find_by_name("Web") is not None
    assert list(config.job_queues)[0].name == "Web"


def test_rqt_not_enabled_for_render_worker_without_traffic(config, monkeypatch):
    monkeypatch.setenv("RENDER_SERVICE_NAME", "worker")
    monkeypatch.setenv("RENDER_SERVICE_TYPE", "worker")
    assert not config.rqt_enabled()


def test_heroku_config_var_conflict_warned_only_once(config, monkeypatch, caplog):
    monkeypatch.setenv("DYNO", "worker.1")
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web")
    config.active_cpu_sources()
    config.http_name()
    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] HIREFIRE_SERVICE_NAME (web) does not match the Heroku DYNO "
        "prefix (worker). Heroku config vars are app-wide, so this makes every "
        "dyno identify as the same name. Set it inline per process in the "
        "Procfile, or unset it to use automatic detection."
    ]


def test_heroku_config_var_conflict_warning_keeps_names_on_one_line(
    config, monkeypatch, caplog
):
    monkeypatch.setenv("DYNO", "worker\n\x1bforged.1")
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "web\r\n\u2028forged")
    config.active_cpu_sources()
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "\n" not in messages[0]
    assert "\r" not in messages[0]
    assert "\x1b" not in messages[0]
    assert "\u2028" not in messages[0]
    assert "HIREFIRE_SERVICE_NAME (web\\r\\n\\u2028forged)" in messages[0]
    assert "Heroku DYNO prefix (worker\\n\\x1bforged)" in messages[0]


def test_a_handover_applies_only_to_a_platform_web_process_that_has_not_served_a_request(
    config, monkeypatch
):
    monkeypatch.setenv("DYNO", "worker.1")
    assert not config.prefork_web_handoff()

    monkeypatch.setenv("DYNO", "web.1")
    assert config.prefork_web_handoff()

    config.mark_http_active()
    assert not config.prefork_web_handoff()

    monkeypatch.delenv("DYNO")
    assert not config.prefork_web_handoff()


class LockThatAnotherThreadHeld:
    def __init__(self, meanwhile):
        self._meanwhile = meanwhile

    def __enter__(self):
        self._meanwhile()

    def __exit__(self, *error):
        return False


def test_a_thread_that_waited_for_the_buffer_takes_the_one_another_thread_made(config):
    made = Buffer()
    config._mutex = LockThatAnotherThreadHeld(lambda: setattr(config, "_buffer", made))

    assert config.buffer is made


def test_a_thread_that_waited_for_the_dispatcher_takes_the_one_another_thread_made(
    config,
):
    made = Dispatcher(config)
    config._mutex = LockThatAnotherThreadHeld(
        lambda: setattr(config, "_dispatcher", made)
    )

    assert config.dispatcher is made


def test_a_request_queue_time_without_a_token_is_dropped_and_starts_nothing(config):
    config.sample_request_queue_time(5)

    assert config.buffer.flush() == {}
    assert not config.rqt_enabled()
    assert not config.dispatcher.running()


def test_a_request_without_an_identity_warns_once_that_its_samples_are_dropped(
    config, caplog
):
    config.token = "token"
    config.mark_http_active()

    assert config.http_source() is None
    assert config.http_source() is None

    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Request queue time samples dropped: process identity "
        "is unresolved. Set HIREFIRE_SERVICE_NAME or DYNO."
    ]


def test_no_warning_about_dropped_samples_without_a_token_or_without_a_request(
    config, caplog
):
    without_a_request = Configuration()
    without_a_request.token = "token"
    config.mark_http_active()

    assert config.http_source() is None
    assert without_a_request.http_source() is None

    assert caplog.records == []


def test_an_identity_of_exactly_the_byte_limit_is_used(config, monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "w" * 128)

    assert config.soft_identity() == "w" * 128


def test_unlocking_after_a_fork_replaces_a_lock_another_thread_held(config):
    held = config._mutex
    held.acquire()

    config.unlock_after_fork()

    assert config._mutex is not held
    assert isinstance(config.buffer, Buffer)


@pytest.mark.parametrize(
    "invalidate",
    [
        lambda config: setattr(config, "token", ""),
        lambda config: config.reset_request_source(),
        lambda config: config.reset_after_fork(),
    ],
    ids=["token_cleared", "reset_request_source", "reset_after_fork"],
)
def test_concurrent_invalidation_prevents_caching_stale_request_source(
    config, monkeypatch, invalidate
):
    monkeypatch.setenv("DYNO", "web.1")
    config.token = "token"

    def invalidate_during_start():
        invalidate(config)
        return False

    monkeypatch.setattr(config.dispatcher, "start", invalidate_during_start)
    config.sample_request_queue_time(5)

    assert config._request_source is None


def test_concurrent_token_clear_during_cached_request_leaves_request_source_cleared(
    config, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    config.token = "token"
    monkeypatch.setattr(config.dispatcher, "start", lambda: False)
    config.sample_request_queue_time(5)
    assert config._request_source is not None

    def clear_token():
        config.token = ""
        return False

    monkeypatch.setattr(config.dispatcher, "start", clear_token)
    config.sample_request_queue_time(6)

    assert config._request_source is None
    assert not config.samples_requests()


def test_cached_request_path_skips_mutex_and_resets_when_dispatcher_starts(
    config, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    config.token = "token"
    monkeypatch.setattr(config.dispatcher, "start", lambda: False)
    config.sample_request_queue_time(5)
    assert config._request_source is not None

    acquisitions = []

    class CountingLock:
        def __enter__(self):
            acquisitions.append(True)

        def __exit__(self, *_exc):
            return False

    config._mutex = CountingLock()
    config.sample_request_queue_time(6)
    assert acquisitions == []

    generation = config._request_source_generation
    monkeypatch.setattr(config.dispatcher, "start", lambda: True)
    config.sample_request_queue_time(7)
    assert config._request_source is None
    assert config._request_source_generation == generation + 1


def test_unresolved_identity_request_does_not_cache_source_when_dispatcher_already_runs(
    config, monkeypatch
):
    config.token = "token"
    monkeypatch.setattr(config.dispatcher, "start", lambda: False)

    config.sample_request_queue_time(5)

    assert config._request_source is None
    assert config.buffer.flush() == {}
