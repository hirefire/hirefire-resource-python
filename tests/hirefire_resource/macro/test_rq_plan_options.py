import pytest

redis = pytest.importorskip("redis")

from hirefire_resource.macro import rq as rq_macro  # noqa: E402


def test_plan_connection_options_empty_without_env():
    assert rq_macro.plan_connection_options() == {}


def test_plan_connection_options_prefer_hirefire_rq_url(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", "redis://hf/1")
    assert rq_macro.plan_connection_options() == {"redis_url": "redis://hf/1"}


def test_plan_connection_options_ignore_blank(monkeypatch):
    monkeypatch.setenv("HIREFIRE_RQ_URL", "   ")
    assert rq_macro.plan_connection_options() == {}


def test_supports_plan_strategy():
    assert rq_macro.supports_plan_strategy("jql")
    assert rq_macro.supports_plan_strategy("jqs")


def test_plan_options_allowlist_skip_working_for_jqs():
    options = rq_macro.plan_options(
        "jqs", {"skip_working": True, "redis_url": "redis://other/0"}
    )

    assert options == {"skip_working": True}


def test_plan_options_keep_a_false_skip_working():
    assert rq_macro.plan_options("jqs", {"skip_working": False}) == {
        "skip_working": False
    }


def test_plan_options_drop_a_non_boolean_skip_working():
    assert rq_macro.plan_options("jqs", {"skip_working": "true"}) == {}
    assert rq_macro.plan_options("jqs", {"skip_working": 1}) == {}
    assert rq_macro.plan_options("jqs", {"skip_working": None}) == {}
    assert rq_macro.plan_options("jqs", None) == {}


def test_plan_options_jql_never_receives_skip_working():
    assert rq_macro.plan_options("jql", {"skip_working": True}) == {}


def test_sample_wave_hooks_default_to_noops():
    from hirefire_resource.plan import hooks

    assert rq_macro.before_sample_job_queues is hooks.before_sample_job_queues
    assert rq_macro.after_sample_job_queues is hooks.after_sample_job_queues
    assert rq_macro.reinit_after_fork is hooks.reinit_after_fork
    assert rq_macro.before_sample_job_queues() is None
    assert rq_macro.after_sample_job_queues("token") is None
    assert rq_macro.reinit_after_fork() is None


def test_the_macro_takes_the_strategies_and_options_the_server_sends():
    assert rq_macro.supports_plan_strategy("jqs") is True
    assert rq_macro.supports_plan_strategy("jql") is True
    assert rq_macro.queues_required() is False
    assert hasattr(rq_macro, "job_queue_working") is True
    assert rq_macro.plan_options("jqs", {"skip_working": True}) == {
        "skip_working": True
    }
    assert rq_macro.plan_options("jqs", {}) == {}
    assert rq_macro.plan_options("jql", {"skip_working": True}) == {}


def test_plan_source_is_the_url_a_plan_sample_reads_without_its_credentials(
    monkeypatch,
):
    monkeypatch.setenv("REDIS_URL", "redis://user:secret@env-host:6379/2")

    assert rq_macro.plan_source() == "redis://***@env-host:6379/2"
    assert rq_macro.plan_source(redis_url="redis://hf/1") == "redis://hf/1"
    assert rq_macro.plan_source(redis_url="redis://hf/1?password=secret") == (
        "redis://hf/1"
    )
