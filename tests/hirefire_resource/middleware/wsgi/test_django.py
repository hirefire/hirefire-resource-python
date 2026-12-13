import io
import pickle
import time
from unittest.mock import patch
from wsgiref.util import FileWrapper

import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import re_path
from freezegun import freeze_time

from hirefire_resource import HireFire
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware.wsgi.django import HireFireMiddleware
from hirefire_resource.requests import Requests
from tests.helpers import STARTING, at, boot_in_a_new_process


def catch_all(request):
    return HttpResponse("DEFAULT")


def open_until(request):
    return HttpResponse(repr(HireFire.configuration.requests.open_until()))


def boom(request):
    raise RuntimeError("boom")


def stream(request):
    return StreamingHttpResponse(iter([b"a", b"b"]))


def file(request):
    return FileResponse(io.BytesIO(b"file"))


urlpatterns = [
    re_path(r"^open$", open_until),
    re_path(r"^stream$", stream),
    re_path(r"^file$", file),
    re_path(r"^boom$", boom),
    re_path(r"^.*$", catch_all),
]


@pytest.fixture(autouse=True)
def app():
    with override_settings(
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["testserver"],
        MIDDLEWARE=["hirefire_resource.middleware.wsgi.django.HireFireMiddleware"],
    ):
        yield


@pytest.fixture
def client():
    return Client()


def test_pass_through_without_token(client):
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.dyno("worker", lambda: 1.23)
        response = client.get(
            "/any", HTTP_X_REQUEST_START=str(int(time.time() * 1000 - 5))
        )
        assert response.status_code == 200
        assert response.content.decode("utf-8") == "DEFAULT"
        mock_start.assert_not_called()


@freeze_time("2000-01-01 00:00:00")
def test_samples_without_web_dyno_via_identity(client, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start") as mock_start:
        response = client.get(
            "/any", HTTP_X_REQUEST_START=str(int(time.time() * 1000 - 5))
        )
        assert response.status_code == 200
        assert response.content.decode("utf-8") == "DEFAULT"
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
            "/any", HTTP_X_QUEUE_START=str(int(time.time() * 1000 - 5))
        )
        assert response.status_code == 200
        assert response.content.decode("utf-8") == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }


DJANGO_WITH_LOGGING = (
    "import django\n"
    "from django.conf import settings\n"
    "settings.configure(LOGGING={logging!r})\n"
    "django.setup()"
)


def test_under_the_default_logging_of_django_the_lines_are_printed_to_stdout():
    result = boot_in_a_new_process(DJANGO_WITH_LOGGING.format(logging={}))

    assert STARTING in result.stdout.splitlines()
    assert "HireFire" not in result.stderr


def test_under_a_django_with_a_root_handler_the_lines_take_its_format():
    logging = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"host": {"format": "host %(levelname)s %(message)s"}},
        "handlers": {
            "console": {"class": "logging.StreamHandler", "formatter": "host"}
        },
        "root": {"handlers": ["console"], "level": "INFO"},
    }

    result = boot_in_a_new_process(DJANGO_WITH_LOGGING.format(logging=logging))

    assert f"host INFO {STARTING}" in result.stderr.splitlines()
    assert "HireFire" not in result.stdout


def test_a_request_holds_its_slot_while_the_view_runs_it(client, set_HIREFIRE_TOKEN):
    with freeze_time(at(1000)):
        response = client.get("/open")

    assert response.content.decode("utf-8") == "1000"
    assert HireFire.configuration.requests.open_until() is None


def test_a_request_skips_slot_tracking_and_wrapping_without_a_token(client):
    response = client.get("/any")
    assert response.status_code == 200
    assert HireFire.configuration._requests is None

    with freeze_time(at(1000)):
        response = client.get("/open")

    assert response.content.decode("utf-8") == "None"

    stream_response = StreamingHttpResponse(iter([b"a", b"b"]))
    original_close = stream_response.close
    middleware = HireFireMiddleware(lambda request: stream_response)
    returned = middleware(RequestFactory().get("/stream"))
    assert returned is stream_response
    assert returned.close == original_close


def test_a_request_whose_view_raises_frees_its_slot(set_HIREFIRE_TOKEN):
    with pytest.raises(RuntimeError):
        Client(raise_request_exception=True).get("/boom")

    assert HireFire.configuration.requests.open_until() is None


def test_a_request_of_a_threaded_server_never_holds_its_process(
    client, set_HIREFIRE_TOKEN
):
    response = client.get("/open", **{"wsgi.multithread": True})

    assert response.content.decode("utf-8") == "None"


def _served(path, **environ):
    request = RequestFactory().get(path)
    return WSGIHandler()({**request.environ, **environ}, lambda status, headers: None)


def _open_until():
    return HireFire.configuration.requests.open_until()


def test_a_streaming_response_holds_its_slot_until_it_is_closed(set_HIREFIRE_TOKEN):
    with freeze_time(at(1000)):
        response = _served("/stream")

    assert _open_until() == 1000
    assert b"".join(response) == b"ab"
    assert _open_until() == 1000

    response.close()

    assert _open_until() is None


def test_a_streaming_response_closed_twice_frees_its_slot_once(
    monkeypatch, set_HIREFIRE_TOKEN
):
    finished = []
    monkeypatch.setattr(Requests, "finish", lambda requests: finished.append(1))
    response = _served("/stream")

    response.close()
    response.close()

    assert finished == [1]


def test_a_file_response_is_sent_through_the_file_wrapper_and_holds_its_slot_until_it_is_closed(
    set_HIREFIRE_TOKEN,
):
    with freeze_time(at(1000)):
        response = _served("/file", **{"wsgi.file_wrapper": FileWrapper})

    assert isinstance(response, FileWrapper)
    assert _open_until() == 1000

    response.close()

    assert _open_until() is None


def test_a_plain_response_frees_its_slot_when_the_view_returns_and_can_be_pickled(
    set_HIREFIRE_TOKEN,
):
    middleware = HireFireMiddleware(lambda request: HttpResponse("plain"))

    response = middleware(RequestFactory().get("/"))

    assert _open_until() is None
    assert pickle.loads(pickle.dumps(response)).content == b"plain"


class _ClosingBody:
    def __init__(self):
        self.closed = False

    def __iter__(self):
        return iter([b"a"])

    def close(self):
        self.closed = True


def test_a_streaming_response_closes_what_the_view_returned_before_it_frees_its_slot(
    monkeypatch, set_HIREFIRE_TOKEN
):
    body = _ClosingBody()
    closed_at_finish = []
    monkeypatch.setattr(
        Requests, "finish", lambda requests: closed_at_finish.append(body.closed)
    )
    middleware = HireFireMiddleware(lambda request: StreamingHttpResponse(body))
    response = middleware(RequestFactory().get("/"))

    response.close()

    assert closed_at_finish == [True]


def test_a_response_without_a_streaming_attribute_frees_its_slot_when_the_view_returns(
    set_HIREFIRE_TOKEN,
):
    class Plain:
        pass

    middleware = HireFireMiddleware(lambda request: Plain())

    response = middleware(RequestFactory().get("/"))

    assert isinstance(response, Plain)
    assert _open_until() is None


def test_a_slotted_streaming_response_logs_once_and_frees_its_slot(
    set_HIREFIRE_TOKEN, caplog
):
    class SlottedStream:
        __slots__ = ("streaming",)

        def __init__(self):
            self.streaming = True

        @property
        def close(self):
            return lambda: None

    middleware = HireFireMiddleware(lambda request: SlottedStream())

    first = middleware(RequestFactory().get("/"))
    second = middleware(RequestFactory().get("/"))

    assert isinstance(first, SlottedStream)
    assert isinstance(second, SlottedStream)
    assert _open_until() is None
    assert caplog.text.count("[HireFire] Middleware error: AttributeError:") == 1


def test_a_streaming_response_whose_close_raises_still_frees_its_slot(
    set_HIREFIRE_TOKEN,
):
    class FailingCloseStream:
        streaming = True

        def close(self):
            raise RuntimeError("close boom")

    middleware = HireFireMiddleware(lambda request: FailingCloseStream())
    with freeze_time(at(1000)):
        response = middleware(RequestFactory().get("/"))

    assert _open_until() == 1000
    with pytest.raises(RuntimeError, match="close boom"):
        response.close()
    assert _open_until() is None


def test_a_streaming_response_with_non_callable_close_frees_its_slot(
    set_HIREFIRE_TOKEN,
):
    class NonCallableCloseStream:
        streaming = True
        close = False

    middleware = HireFireMiddleware(lambda request: NonCallableCloseStream())
    response = middleware(RequestFactory().get("/"))

    response.close()

    assert _open_until() is None


def test_bookkeeping_errors_do_not_crash_django_requests_and_app_errors_propagate(
    set_HIREFIRE_TOKEN, monkeypatch, caplog
):
    class BrokenRequest:
        @property
        def META(self):
            raise RuntimeError("meta boom")

    middleware = HireFireMiddleware(lambda request: HttpResponse("ok"))
    assert middleware(BrokenRequest()).content == b"ok"
    assert "[HireFire] Middleware error: RuntimeError: meta boom" in caplog.text

    with monkeypatch.context() as scoped:
        scoped.setattr(
            Requests,
            "start",
            lambda _self, _cap: (_ for _ in ()).throw(ValueError("start")),
        )
        assert middleware(RequestFactory().get("/")).content == b"ok"
    assert "[HireFire] Middleware error: ValueError: start" in caplog.text

    monkeypatch.setattr(
        Requests, "finish", lambda _self: (_ for _ in ()).throw(TypeError("finish"))
    )
    raising = HireFireMiddleware(
        lambda request: (_ for _ in ()).throw(LookupError("view boom"))
    )
    with pytest.raises(LookupError, match="view boom"):
        raising(RequestFactory().get("/"))
    assert "[HireFire] Middleware error: TypeError: finish" in caplog.text


def test_duplicate_django_middleware_measures_once_and_preserves_sync_slot_hold(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with (
        override_settings(
            MIDDLEWARE=[
                "hirefire_resource.middleware.wsgi.django.HireFireMiddleware",
                "hirefire_resource.middleware.wsgi.django.HireFireMiddleware",
            ]
        ),
        freeze_time(at(1_700_000_000)),
        patch.object(Dispatcher, "start"),
    ):
        response = client.get(
            "/open", HTTP_X_REQUEST_START=str(int(time.time() * 1000 - 5))
        )

    assert response.content.decode("utf-8") == "1700000000"
    assert _open_until() is None
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        1_700_000_000: {"sum": 5.0, "count": 1}
    }


def test_outer_wsgi_and_django_middleware_measure_once_and_preserve_sync_slot_hold(
    set_HIREFIRE_TOKEN, monkeypatch
):
    from hirefire_resource.middleware.wsgi.flask import (
        HireFireMiddleware as WsgiMiddleware,
    )

    monkeypatch.setenv("DYNO", "web.1")
    wrapped = WsgiMiddleware(WSGIHandler())
    with freeze_time(at(1_700_000_000)), patch.object(Dispatcher, "start"):
        request = RequestFactory().get(
            "/open", HTTP_X_REQUEST_START=str(int(time.time() * 1000 - 5))
        )
        response = wrapped(dict(request.environ), lambda status, headers: None)
        body = b"".join(response)
        response.close()

    assert body == b"1700000000"
    assert _open_until() is None
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        1_700_000_000: {"sum": 5.0, "count": 1}
    }
