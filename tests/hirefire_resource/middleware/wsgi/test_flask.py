import io
import time
from unittest.mock import patch
from wsgiref.util import FileWrapper

import pytest
from flask import Flask
from freezegun import freeze_time

from hirefire_resource import HireFire
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware.wsgi.flask import HireFireMiddleware
from hirefire_resource.requests import Requests
from tests.helpers import STARTING, at, boot_in_a_new_process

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


@pytest.mark.parametrize(
    "wrapped",
    [lambda app: app, lambda app: app.wsgi_app],
    ids=["app", "app.wsgi_app"],
)
def test_the_app_object_and_its_wsgi_app_are_served_and_measured_alike(
    wrapped, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    host = Flask(__name__)
    host.add_url_rule("/", "index", lambda: "index")
    host.wsgi_app = HireFireMiddleware(wrapped(host))

    with freeze_time(at(1_700_000_000)), patch.object(Dispatcher, "start"):
        response = host.test_client().get(
            "/", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )

    assert (response.status_code, response.data) == (200, b"index")
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        1_700_000_000: {"sum": 5.0, "count": 1}
    }


def test_the_app_object_runs_the_middleware_mounted_around_it_once_per_request():
    passes = []

    def passing(name, app):
        def middleware(environ, start_response):
            passes.append(name)
            return app(environ, start_response)

        return middleware

    host = Flask(__name__)
    host.add_url_rule("/", "index", lambda: "index")
    host.wsgi_app = passing("inner", host.wsgi_app)
    host.wsgi_app = HireFireMiddleware(host)
    host.wsgi_app = passing("outer", host.wsgi_app)

    assert host.test_client().get("/").data == b"index"
    assert passes == ["outer", "inner"]


def test_a_middleware_that_keeps_its_app_under_the_name_wsgi_app_is_not_bypassed():
    class SocketIOMiddleware:
        def __init__(self, wsgi_app):
            self.wsgi_app = wsgi_app

        def __call__(self, environ, start_response):
            return [b"socket.io"]

    mounted = HireFireMiddleware(SocketIOMiddleware(app.wsgi_app))

    assert mounted({}, None) == [b"socket.io"]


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


def test_a_request_holds_its_slot_while_the_app_runs_it(client, set_HIREFIRE_TOKEN):
    with freeze_time(at(1000)):
        response = client.get("/open")

    assert response.data.decode("utf-8") == "1000"
    response.close()
    assert HireFire.configuration.requests.open_until() is None


def test_a_request_skips_slot_tracking_and_wrapping_without_a_token(client):
    response = client.get("/any")
    assert response.status_code == 200
    response.close()
    assert HireFire.configuration._requests is None

    with freeze_time(at(1000)):
        response = client.get("/open")

    assert response.data.decode("utf-8") == "None"
    response.close()

    stream = _streaming(dict(SINGLE_THREADED), None)
    result = HireFireMiddleware(lambda environ, start: stream)(
        dict(SINGLE_THREADED), None
    )
    assert result is stream


def test_a_request_whose_app_raises_frees_its_slot(set_HIREFIRE_TOKEN):
    def raising(environ, start_response):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        HireFireMiddleware(raising)({"wsgi.multithread": False}, None)

    assert HireFire.configuration.requests.open_until() is None


def test_a_request_of_a_threaded_server_never_holds_its_process(set_HIREFIRE_TOKEN):
    seen = []

    def app(environ, start_response):
        seen.append(HireFire.configuration.requests.open_until())
        return [b"ok"]

    HireFireMiddleware(app)({"wsgi.multithread": True}, None)

    assert seen == [None]


SINGLE_THREADED = {"wsgi.multithread": False}


def _open_until():
    return HireFire.configuration.requests.open_until()


def _streaming(environ, start_response):
    yield b"a"
    yield b"b"


def test_a_streamed_response_holds_its_slot_until_the_server_closes_it(
    set_HIREFIRE_TOKEN,
):
    with freeze_time(at(1000)):
        result = HireFireMiddleware(_streaming)(dict(SINGLE_THREADED), None)

    assert _open_until() == 1000
    assert b"".join(result) == b"ab"
    assert _open_until() == 1000

    result.close()

    assert _open_until() is None


def test_a_streamed_response_closed_twice_frees_its_slot_once(
    monkeypatch, set_HIREFIRE_TOKEN
):
    finished = []
    monkeypatch.setattr(Requests, "finish", lambda requests: finished.append(1))
    result = HireFireMiddleware(_streaming)(dict(SINGLE_THREADED), None)

    result.close()
    result.close()

    assert finished == [1]


def test_the_close_of_the_app_runs_before_the_slot_is_freed(set_HIREFIRE_TOKEN):
    seen = []

    class Body:
        def __iter__(self):
            return iter([b"ok"])

        def close(self):
            seen.append(_open_until())

    with freeze_time(at(1000)):
        result = HireFireMiddleware(lambda environ, start: Body())(
            dict(SINGLE_THREADED), None
        )
        result.close()

    assert seen == [1000]
    assert _open_until() is None


def test_a_streamed_response_without_a_close_frees_its_slot_when_the_server_closes_it(
    set_HIREFIRE_TOKEN,
):
    class Body:
        def __iter__(self):
            return iter([b"ok"])

    result = HireFireMiddleware(lambda environ, start: Body())(
        dict(SINGLE_THREADED), None
    )
    assert list(result) == [b"ok"]

    result.close()

    assert _open_until() is None


def test_a_streamed_response_with_non_callable_close_frees_its_slot(
    set_HIREFIRE_TOKEN,
):
    class Body:
        close = False

        def __iter__(self):
            return iter([b"ok"])

    result = HireFireMiddleware(lambda environ, start: Body())(
        dict(SINGLE_THREADED), None
    )
    assert list(result) == [b"ok"]

    result.close()

    assert _open_until() is None


def test_a_streamed_response_whose_close_raises_still_frees_its_slot(
    set_HIREFIRE_TOKEN,
):
    class Body:
        def __iter__(self):
            return iter([b"ok"])

        def close(self):
            raise RuntimeError("close boom")

    with freeze_time(at(1000)):
        result = HireFireMiddleware(lambda environ, start: Body())(
            dict(SINGLE_THREADED), None
        )

    assert _open_until() == 1000
    with pytest.raises(RuntimeError, match="close boom"):
        result.close()
    assert _open_until() is None


@pytest.mark.parametrize("body", [[b"ok"], (b"ok",)])
def test_a_list_or_tuple_is_passed_on_and_frees_its_slot_when_the_app_returns(
    body, set_HIREFIRE_TOKEN
):
    result = HireFireMiddleware(lambda environ, start: body)(
        dict(SINGLE_THREADED), None
    )

    assert result is body
    assert _open_until() is None


def test_a_body_of_the_file_wrapper_of_the_server_is_passed_on_for_sendfile(
    set_HIREFIRE_TOKEN,
):
    wrapped = FileWrapper(io.BytesIO(b"file"))
    environ = {**SINGLE_THREADED, "wsgi.file_wrapper": FileWrapper}

    result = HireFireMiddleware(lambda environ, start: wrapped)(environ, None)

    assert result is wrapped
    assert _open_until() is None


def test_a_file_wrapper_that_is_no_class_does_not_stop_the_hold(set_HIREFIRE_TOKEN):
    environ = {**SINGLE_THREADED, "wsgi.file_wrapper": lambda file, size=8192: file}

    result = HireFireMiddleware(_streaming)(environ, None)

    assert _open_until() is not None
    result.close()
    assert _open_until() is None


def test_bookkeeping_errors_do_not_crash_wsgi_requests_and_app_errors_propagate(
    set_HIREFIRE_TOKEN, monkeypatch, caplog
):
    from collections.abc import MutableMapping

    from hirefire_resource.middleware.wsgi import flask as flask_middleware

    class BrokenEnviron(MutableMapping):
        def __getitem__(self, key):
            raise KeyError(key)

        def __setitem__(self, key, value):
            raise RuntimeError("environ boom")

        def __delitem__(self, key):
            pass

        def __iter__(self):
            return iter(())

        def __len__(self):
            return 0

    middleware = HireFireMiddleware(lambda environ, start: [b"ok"])
    assert middleware(BrokenEnviron(), None) == [b"ok"]
    assert "[HireFire] Middleware error: RuntimeError: environ boom" in caplog.text

    with monkeypatch.context() as scoped:
        scoped.setattr(
            flask_middleware,
            "hold_until_closed",
            lambda *_args: (_ for _ in ()).throw(ValueError("hold boom")),
        )
        assert middleware(dict(SINGLE_THREADED), None) == [b"ok"]
    assert _open_until() is None
    assert "[HireFire] Middleware error: ValueError: hold boom" in caplog.text

    monkeypatch.setattr(
        Requests, "finish", lambda _self: (_ for _ in ()).throw(TypeError("finish"))
    )
    raising = HireFireMiddleware(
        lambda environ, start: (_ for _ in ()).throw(LookupError("app boom"))
    )
    with pytest.raises(LookupError, match="app boom"):
        raising(dict(SINGLE_THREADED), None)
    assert "[HireFire] Middleware error: TypeError: finish" in caplog.text


def test_double_mounted_middleware_measures_once_and_preserves_sync_slot_hold(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    seen_open = []

    def inner(environ, start_response):
        seen_open.append(_open_until())
        return [b"ok"]

    wrapped = HireFireMiddleware(HireFireMiddleware(inner))
    with freeze_time(at(1_700_000_000)), patch.object(Dispatcher, "start"):
        environ = {
            **SINGLE_THREADED,
            "HTTP_X_REQUEST_START": str(int(time.time() * 1000 - 5)),
        }
        assert wrapped(environ, None) == [b"ok"]

    assert seen_open == [1_700_000_000]
    assert _open_until() is None
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        1_700_000_000: {"sum": 5.0, "count": 1}
    }
