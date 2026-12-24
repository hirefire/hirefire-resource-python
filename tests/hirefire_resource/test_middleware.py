import time
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from hirefire_resource import HireFire, host, identity
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware import (
    MEASURED,
    calculate_request_queue_time,
    mark_measured,
    process_request_queue_time,
)
from hirefire_resource.middleware.asgi import (
    HireFireMiddleware,
    request_start_from_scope,
)
from hirefire_resource.middleware.wsgi import request_start_from_environ
from tests.helpers import at


def recent_request_start():
    return str(int(time.time() * 1000) - 5)


def test_an_internal_failure_does_not_break_the_request(
    set_HIREFIRE_TOKEN, caplog, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    with patch.object(Dispatcher, "start", side_effect=RuntimeError("no threads")):
        process_request_queue_time(recent_request_start())

    assert "Middleware error" in caplog.text
    data = HireFire.configuration.buffer.flush()
    assert "web" in data and "rqt" in data["web"]


def test_requests_that_fail_the_same_way_log_one_line_with_the_error_class(
    set_HIREFIRE_TOKEN, caplog, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start", side_effect=RuntimeError("no threads")):
        for _ in range(100):
            process_request_queue_time(recent_request_start())
    with patch.object(Dispatcher, "start", side_effect=OSError("no memory")):
        for _ in range(100):
            process_request_queue_time(recent_request_start())

    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Middleware error: RuntimeError: no threads",
        "[HireFire] Middleware error: OSError: no memory",
    ]


def test_an_error_whose_text_cannot_be_built_does_not_break_the_request(
    set_HIREFIRE_TOKEN, caplog, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")

    class Unreadable(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    with patch.object(Dispatcher, "start", side_effect=Unreadable()):
        process_request_queue_time(recent_request_start())

    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Middleware error: an error that cannot be shown (Unreadable)"
    ]


def test_a_raising_logger_does_not_break_the_request(set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    class RaisingLogger:
        def error(self, message):
            raise RuntimeError("logger down")

    HireFire.configuration.logger = RaisingLogger()

    with patch.object(Dispatcher, "start", side_effect=RuntimeError("no threads")):
        process_request_queue_time(recent_request_start())

    data = HireFire.configuration.buffer.flush()
    assert "web" in data and "rqt" in data["web"]


def test_a_raising_http_source_sample_does_not_start_the_dispatcher(
    set_HIREFIRE_TOKEN, caplog, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")

    class Boom:
        def sample(self, _value):
            raise RuntimeError("sample boom")

    with patch.object(HireFire.configuration, "http_source", return_value=Boom()):
        with patch.object(Dispatcher, "start") as start:
            process_request_queue_time(recent_request_start())
            start.assert_not_called()

    assert not HireFire.configuration.dispatcher.running()
    assert "Middleware error" in caplog.text


def test_no_request_start_header_is_a_noop(set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    with patch.object(Dispatcher, "start") as start:
        process_request_queue_time(None)
        process_request_queue_time("")

    assert "web" not in HireFire.configuration.buffer.flush()
    start.assert_not_called()


def test_ignores_unparseable_request_start(set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    with patch.object(Dispatcher, "start") as start:
        process_request_queue_time("garbage")

    assert "web" not in HireFire.configuration.buffer.flush()
    start.assert_not_called()


def test_request_start_from_scope_handles_non_utf8_bytes():
    scope = {"headers": [(b"x-request-start", b"t=\xff\xfe")]}

    value = request_start_from_scope(scope)

    assert value is not None
    assert calculate_request_queue_time(value) is None


def test_request_start_from_scope_reads_x_queue_start_when_request_start_is_absent():
    scope = {"headers": [(b"x-queue-start", b"1700000000000")]}
    assert request_start_from_scope(scope) == "1700000000000"


def test_request_start_from_scope_falls_back_to_x_queue_start_when_request_start_is_blank():
    scope = {
        "headers": [
            (b"x-request-start", b"   "),
            (b"x-queue-start", b"1700000000000"),
        ]
    }
    assert request_start_from_scope(scope) == "1700000000000"


def test_request_start_from_scope_accepts_str_header_names_and_values():
    scope = {"headers": [("X-Request-Start", "1700000000000")]}
    assert request_start_from_scope(scope) == "1700000000000"


def test_request_start_from_scope_prefers_x_request_start_over_x_queue_start():
    scope = {
        "headers": [
            (b"x-queue-start", b"1699999996000"),
            (b"x-request-start", b"1700000000000"),
        ]
    }
    assert request_start_from_scope(scope) == "1700000000000"


def test_process_request_queue_time_extract_failures_are_swallowed(
    set_HIREFIRE_TOKEN, caplog
):
    called = []

    def boom():
        called.append(True)
        raise AttributeError("bad headers")

    process_request_queue_time(extract=boom)

    assert called == [True]
    assert "[HireFire] Middleware error: AttributeError: bad headers" in caplog.text


def test_request_start_from_environ_reads_x_queue_start_when_request_start_is_absent():
    environ = {"HTTP_X_QUEUE_START": "1700000000000"}
    assert request_start_from_environ(environ) == "1700000000000"


def test_request_start_from_environ_prefers_x_request_start_over_x_queue_start():
    environ = {
        "HTTP_X_REQUEST_START": "1700000000000",
        "HTTP_X_QUEUE_START": "1699999996000",
    }
    assert request_start_from_environ(environ) == "1700000000000"


@pytest.mark.parametrize("blank", ["   ", "  \t  "])
def test_request_start_from_environ_falls_back_to_x_queue_start_when_request_start_is_blank(
    blank,
):
    environ = {
        "HTTP_X_REQUEST_START": blank,
        "HTTP_X_QUEUE_START": "1700000000000",
    }
    assert request_start_from_environ(environ) == "1700000000000"


def test_normalizes_every_precision_variant_to_the_same_queue_time():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("t=1700000000.250") == 750
        assert calculate_request_queue_time("t=1700000000250") == 750
        assert calculate_request_queue_time("1700000000250") == 750
        assert calculate_request_queue_time("1700000000250000") == 750
        assert calculate_request_queue_time("1700000000250000000") == 750


def test_clamps_a_future_request_start_to_zero():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("1700000005000") == 0


def test_clamps_a_future_microsecond_start_to_zero():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("1700000005000000") == 0


def test_counts_an_over_the_limit_nanosecond_start_as_the_limit():
    with freeze_time(at(1_700_000_000)):
        assert calculate_request_queue_time("1699999000000000000") == 60_000


def test_lower_guard_boundary_accepts_1e9_and_rejects_below():
    with freeze_time(at(1_000_000_001)):
        assert calculate_request_queue_time("1000000000") == 1000
        assert calculate_request_queue_time("999999999") is None


def test_cap_boundary_keeps_exactly_the_limit_and_counts_one_over_as_the_limit():
    with freeze_time(at(1_700_000_000)):
        assert calculate_request_queue_time("1699999940000") == 60_000
        assert calculate_request_queue_time("1699999939999") == 60_000


def test_proxy_folded_request_start_uses_the_leading_timestamp():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("1700000000000, 1700000000500") == 1000
        assert (
            calculate_request_queue_time("t=1700000000.000, t=1700000000.500") == 1000
        )


def test_marks_http_active_for_tokened_request_without_platform_web_role(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "api")
    with patch.object(Dispatcher, "start"):
        HireFire.boot()

    assert not HireFire.configuration.rqt_enabled()
    with patch.object(Dispatcher, "start"):
        process_request_queue_time(str(int(time.time() * 1000) - 1000))

    assert HireFire.configuration.rqt_enabled()
    data = HireFire.configuration.buffer.flush()
    assert "api" in data and "rqt" in data["api"]


def test_does_not_sample_without_identity_or_explicit_http_name(set_HIREFIRE_TOKEN):
    with patch.object(Dispatcher, "start"):
        process_request_queue_time(str(int(time.time() * 1000) - 5))
    assert HireFire.configuration.buffer.flush() == {}


def test_does_not_mark_http_active_without_token(monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "api")
    HireFire.boot()
    process_request_queue_time(str(int(time.time() * 1000) - 5))
    assert not HireFire.configuration.rqt_enabled()
    assert HireFire.configuration.buffer.flush() == {}


def count_identity_resolutions(monkeypatch):
    resolved = []
    resolve = identity.resolve
    monkeypatch.setattr(identity, "resolve", lambda: resolved.append(1) or resolve())
    return resolved


def test_requests_resolve_the_identity_once_while_the_dispatcher_runs(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    resolved = count_identity_resolutions(monkeypatch)

    with patch.object(Dispatcher, "start", return_value=False):
        for _ in range(3):
            process_request_queue_time(recent_request_start())

    assert len(resolved) == 1
    (bucket,) = HireFire.configuration.buffer.flush()["web"]["rqt"].values()
    assert bucket["count"] == 3


def test_the_request_after_a_dispatcher_start_resolves_the_identity_again(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    resolved = count_identity_resolutions(monkeypatch)

    with patch.object(Dispatcher, "start", return_value=True):
        process_request_queue_time(recent_request_start())
        process_request_queue_time(recent_request_start())

    assert len(resolved) == 2


def test_the_request_after_a_new_token_or_a_fork_resolves_the_identity_again(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    resolved = count_identity_resolutions(monkeypatch)

    with patch.object(Dispatcher, "start", return_value=False):
        process_request_queue_time(recent_request_start())
        HireFire.configuration.token = "another-token"
        process_request_queue_time(recent_request_start())
        HireFire.configuration.reset_after_fork()
        process_request_queue_time(recent_request_start())

    assert len(resolved) == 3


def test_a_request_without_a_token_reads_no_header():
    read = []

    process_request_queue_time(extract=lambda: read.append(1))

    assert read == []


@pytest.mark.parametrize("dyno", ["run.4821", "release.7310"])
def test_a_request_in_a_one_off_dyno_is_not_measured_and_starts_nothing(
    dyno, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", dyno)
    read = []

    with patch.object(Dispatcher, "start") as start:
        process_request_queue_time(extract=lambda: read.append(1))
        HireFire.configuration.sample_request_queue_time(5)

    assert read == []
    start.assert_not_called()
    assert HireFire.configuration.buffer.flush() == {}


def test_ignores_non_finite_request_start_headers():
    assert calculate_request_queue_time("NaN") is None
    assert calculate_request_queue_time("Infinity") is None
    assert calculate_request_queue_time("t=Infinity") is None
    assert calculate_request_queue_time("1e500") is None


def test_rounds_a_fractional_millisecond_remainder():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("t=1700000000.2506") == 749


def test_rounds_exact_half_up():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("1700000000000.5") == 999


def test_rounds_a_fractional_nanosecond_remainder():
    with freeze_time(at(1_700_000_001)):
        assert calculate_request_queue_time("1700000000250600000") == 749


def test_drops_a_negative_request_start():
    assert calculate_request_queue_time("-1700000000250") is None


def test_ignores_non_ascii_digits_in_request_start():
    with freeze_time(at(1_700_000_001)):
        assert (
            calculate_request_queue_time(
                "t=\u0661\u0667\u0660\u0660\u0660\u0660\u0660\u0660\u0660\u0660"
            )
            is None
        )
        assert (
            calculate_request_queue_time(
                "\uff11\uff17\uff10\uff10\uff10\uff10\uff10\uff10\uff10\uff10"
            )
            is None
        )


def test_the_first_request_of_a_uwsgi_worker_starts_the_dispatcher_its_parent_did_not(
    set_HIREFIRE_TOKEN, monkeypatch
):
    from tests.dispatcher_helpers import answer, ingest

    monkeypatch.setenv("DYNO", "web.1")
    uwsgi = SimpleNamespace(worker_id=lambda: 0)
    monkeypatch.setattr(host, "uwsgi", uwsgi)
    HireFire.boot()
    assert not HireFire.configuration.dispatcher.running()

    uwsgi.worker_id = lambda: 1
    with ingest(lambda _body: answer()):
        process_request_queue_time(recent_request_start())
        assert HireFire.configuration.dispatcher.running()
        HireFire.configuration.stop_dispatcher(flush=False)


def test_a_request_start_with_spaces_around_it_is_read(set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("HIREFIRE_SERVICE_NAME", "api")
    start = f"  t={time.time() - 1:.3f}  "

    with patch.object(Dispatcher, "start"):
        process_request_queue_time(start)

    assert "rqt" in HireFire.configuration.buffer.flush()["api"]


def test_a_start_at_the_edge_of_a_unit_is_read_in_the_smaller_unit():
    with freeze_time(at(1_700_000_000)):
        assert calculate_request_queue_time("100000000000") == 60_000
        assert calculate_request_queue_time("100000000000000") == 60_000
        assert calculate_request_queue_time("100000000000000000") == 60_000


def test_request_start_from_scope_reads_no_other_header():
    scope = {"headers": [(b"host", b"1700000000000")]}

    assert request_start_from_scope(scope) is None


def test_request_start_from_scope_takes_the_first_of_two_queue_start_headers():
    scope = {"headers": [(b"x-queue-start", b"first"), (b"x-queue-start", b"second")]}

    assert request_start_from_scope(scope) == "first"


def test_request_start_from_scope_does_not_decode_unrelated_headers():
    class UntouchedValue:
        def __str__(self):
            raise AssertionError("unrelated header was decoded")

    scope = {
        "headers": [
            (b"cookie", UntouchedValue()),
            (b"x-request-start", b"1700000000000"),
            (b"authorization", UntouchedValue()),
        ]
    }

    assert request_start_from_scope(scope) == "1700000000000"


def test_mark_measured_marks_mutable_mappings_once_and_respects_readonly_mappings():
    environ = {}
    assert mark_measured(environ) is True
    assert environ[MEASURED] is True
    assert mark_measured(environ) is False

    assert mark_measured(MappingProxyType({MEASURED: True})) is False
    assert mark_measured(MappingProxyType({})) is True
    assert mark_measured(None) is True


def test_process_request_queue_time_passes_source_to_extract(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    seen = []

    def extract(source):
        seen.append(source)
        return recent_request_start()

    with patch.object(Dispatcher, "start"):
        process_request_queue_time(extract=extract, source={})

    assert seen == [{}]
    assert "rqt" in HireFire.configuration.buffer.flush()["web"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_type", ["websocket", "lifespan"])
async def test_non_http_scopes_pass_through_without_sampling(scope_type):
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])

    async def receive():
        return {}

    async def send(_message):
        pass

    middleware = HireFireMiddleware(inner)
    with patch(
        "hirefire_resource.middleware.asgi.process_request_queue_time"
    ) as process:
        await middleware({"type": scope_type, "headers": []}, receive, send)

    assert calls == [scope_type]
    process.assert_not_called()


@pytest.mark.asyncio
async def test_scope_without_type_passes_through_without_error():
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope)

    async def receive():
        return {}

    async def send(_message):
        pass

    middleware = HireFireMiddleware(inner)
    await middleware({}, receive, send)

    assert calls == [{}]


@pytest.mark.asyncio
async def test_asgi_buffers_the_sample_of_a_request_before_its_second_is_named(
    set_HIREFIRE_TOKEN, monkeypatch
):
    from hirefire_resource.requests import Requests

    monkeypatch.setenv("DYNO", "web.1")
    buffered = []

    async def inner(scope, receive, send):
        pass

    monkeypatch.setattr(
        Requests,
        "attend",
        lambda _self, _loop, _measured: buffered.append(
            HireFire.configuration.buffer.flush()
        ),
    )
    headers = [(b"x-request-start", recent_request_start().encode())]
    with patch.object(Dispatcher, "start"):
        await HireFireMiddleware(inner)(
            {"type": "http", "headers": headers}, None, None
        )

    assert ["rqt" in metrics["web"] for metrics in buffered] == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_start", "measured"),
    [(recent_request_start, True), (lambda: "yesterday", False), (lambda: "", False)],
)
async def test_asgi_attends_a_loop_with_whether_the_request_was_measured(
    set_HIREFIRE_TOKEN, monkeypatch, request_start, measured
):
    from hirefire_resource.requests import Requests

    monkeypatch.setenv("DYNO", "web.1")
    attended = []

    async def inner(scope, receive, send):
        pass

    monkeypatch.setattr(
        Requests, "attend", lambda _self, _loop, seen: attended.append(seen)
    )
    headers = [(b"x-request-start", request_start().encode())]
    with patch.object(Dispatcher, "start"):
        await HireFireMiddleware(inner)(
            {"type": "http", "headers": headers}, None, None
        )

    assert attended == [measured]


@pytest.mark.asyncio
async def test_asgi_attend_error_does_not_fail_the_request(
    set_HIREFIRE_TOKEN, monkeypatch
):
    from hirefire_resource.requests import Requests

    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])

    async def receive():
        return {}

    async def send(_message):
        pass

    monkeypatch.setattr(
        Requests,
        "attend",
        lambda _self, _loop, _measured: (_ for _ in ()).throw(RuntimeError("no loop")),
    )
    middleware = HireFireMiddleware(inner)
    await middleware({"type": "http", "headers": []}, receive, send)

    assert calls == ["http"]


@pytest.mark.asyncio
async def test_asgi_mark_error_logs_once_and_passes_through(caplog):
    from collections.abc import MutableMapping

    class BrokenScope(MutableMapping):
        def __getitem__(self, key):
            if key == "type":
                return "http"
            raise KeyError(key)

        def __setitem__(self, key, value):
            raise RuntimeError("scope boom")

        def __delitem__(self, key):
            pass

        def __iter__(self):
            return iter(("type",))

        def __len__(self):
            return 1

    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])

    async def receive():
        return {}

    async def send(_message):
        pass

    middleware = HireFireMiddleware(inner)
    await middleware(BrokenScope(), receive, send)

    assert calls == ["http"]
    assert "[HireFire] Middleware error: RuntimeError: scope boom" in caplog.text
