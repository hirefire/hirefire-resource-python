import pytest

from hirefire_resource.macro.helpers.redis import redis_tls_options


@pytest.mark.parametrize("url", ["rediss://host:6379/0", "REDISS://host:6379/0"])
def test_on_heroku_a_rediss_url_is_read_without_verifying_the_certificate(
    url, monkeypatch
):
    monkeypatch.setenv("DYNO", "worker.1")

    assert redis_tls_options(url) == {"ssl_cert_reqs": "none"}


def test_on_heroku_a_redis_url_without_tls_gets_no_tls_option(monkeypatch):
    monkeypatch.setenv("DYNO", "worker.1")

    assert redis_tls_options("redis://host:6379/0") == {}


def test_off_heroku_a_rediss_url_is_verified():
    assert redis_tls_options("rediss://host:6379/0") == {}
