import time
from unittest.mock import patch

import pytest
from flask import Flask
from freezegun import freeze_time

from hirefire_resource import HireFire
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware.wsgi.flask import HireFireMiddleware
from tests.helpers import (  # noqa: F401
    STARTING,
    at,
    boot_in_a_new_process,
    set_HIREFIRE_TOKEN,
)

app = Flask(__name__)
app.wsgi_app = HireFireMiddleware(app.wsgi_app)
app.config["TESTING"] = True


@app.route("/boom")
def boom():
    raise RuntimeError("boom from the app")


@app.route("/open")
def open_until():
    return repr(HireFire.configuration.requests.open_until())


@app.route("/<path:path>")
def catch_all(path):
    return "DEFAULT", 200


@pytest.fixture
def client():
    with app.test_client() as client:
        yield client


def test_pass_through_without_token(client):
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.dyno("web")
            config.dyno("worker", lambda: 1.23)
        response = client.get(
            "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.data.decode("utf-8") == "DEFAULT"
        mock_start.assert_not_called()


@freeze_time("2000-01-01 00:00:00")
def test_samples_without_web_dyno_via_identity(client, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start") as mock_start:
        response = client.get(
            "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.data.decode("utf-8") == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }
        mock_start.assert_called()


@freeze_time("2000-01-01 00:00:00")
def test_samples_web_and_starts_dispatcher(client, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start") as mock_start:
        response = client.get(
            "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.data.decode("utf-8") == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }
        mock_start.assert_called()


@freeze_time("2000-01-01 00:00:00")
def test_falls_back_to_x_queue_start(client, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        response = client.get(
            "/any", headers={"X-Queue-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.data.decode("utf-8") == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }


def test_info_path_is_passed_through_to_the_app(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        response = client.get("/hirefire/SOME_TOKEN/info")

    assert response.status_code == 200
    assert response.data.decode("utf-8") == "DEFAULT"
    assert HireFire.configuration.buffer.flush() == {}


def test_an_error_raised_by_the_host_app_still_propagates(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        with pytest.raises(RuntimeError, match="boom from the app"):
            client.get(
                "/boom",
                headers={"X-Request-Start": str(int(time.time() * 1000 - 5))},
            )


def test_under_a_flask_app_without_a_logging_configuration_the_lines_are_printed_to_stdout():
    result = boot_in_a_new_process(
        "from flask import Flask\napp = Flask('host')\napp.logger.warning('host line')"
    )

    assert STARTING in result.stdout.splitlines()
    assert "HireFire" not in result.stderr


def test_under_a_flask_app_with_the_logging_configuration_of_its_documentation_the_lines_take_its_format():
    config = {
        "version": 1,
        "formatters": {"default": {"format": "host %(levelname)s %(message)s"}},
        "handlers": {
            "wsgi": {
                "class": "logging.StreamHandler",
                "stream": "ext://flask.logging.wsgi_errors_stream",
                "formatter": "default",
            }
        },
        "root": {"level": "INFO", "handlers": ["wsgi"]},
    }

    result = boot_in_a_new_process(
        "from logging.config import dictConfig\n"
        "from flask import Flask\n"
        f"dictConfig({config!r})\n"
        "app = Flask('host')"
    )

    assert f"host INFO {STARTING}" in result.stderr.splitlines()
    assert "HireFire" not in result.stdout


def test_a_request_holds_its_slot_while_the_app_runs_it(client):
    with freeze_time(at(1000)):
        response = client.get("/open")

    assert response.data.decode("utf-8") == "1000"
    assert HireFire.configuration.requests.open_until() is None


def test_a_request_whose_app_raises_frees_its_slot():
    def raising(environ, start_response):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        HireFireMiddleware(raising)({"wsgi.multithread": False}, None)

    assert HireFire.configuration.requests.open_until() is None


def test_a_request_of_a_threaded_server_never_holds_its_process():
    seen = []

    def app(environ, start_response):
        seen.append(HireFire.configuration.requests.open_until())
        return [b"ok"]

    HireFireMiddleware(app)({"wsgi.multithread": True}, None)

    assert seen == [None]
