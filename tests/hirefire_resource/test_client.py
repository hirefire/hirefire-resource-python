import email.message
import errno
import http.client
import io
import os
import socket
import ssl
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from mocket import Mocket, mocketize
from mocket.mockhttp import Entry

from hirefire_resource import HireFire
from hirefire_resource import client as client_module
from hirefire_resource.client import Client, Deadline, DeadlineReader, Response
from hirefire_resource.configuration import Configuration
from hirefire_resource.errors import RequestError
from hirefire_resource.version import VERSION
from tests.helpers import HIREFIRE_TOKEN, wait_until

PAYLOAD = '[{"name":"web","metrics":{"rqt":{"1000":[]}}}]'
INGEST_URL = "https://data.hirefire.io/metrics/ingest"
LEASE_URL = "https://data.hirefire.io/metrics/lease"


@pytest.fixture
def client():
    return Client(HireFire.configuration)


@pytest.fixture
def server(fake_server, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", HIREFIRE_TOKEN)
    monkeypatch.setenv("HIREFIRE_DATA_URL", fake_server.url)
    return fake_server


def replies(server, *actions):
    queue = list(actions)
    server.handler = lambda request: queue.pop(0) if queue else {"status": 200}


def seconds_until_failure(call, message):
    started = time.monotonic()
    with pytest.raises(RequestError) as failure:
        call()
    assert message in str(failure.value)
    return time.monotonic() - started


def closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def sockets(monkeypatch):
    made = []

    class Recorded(socket.socket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.options = []
            made.append(self)

        def setsockopt(self, *args):
            self.options.append(args)
            return super().setsockopt(*args)

    namespace = SimpleNamespace(**vars(socket))
    namespace.socket = Recorded
    monkeypatch.setattr(client_module, "socket", namespace)
    return made


@pytest.fixture
def steps(monkeypatch):
    log = []

    def logged(owner, name):
        original = getattr(owner, name)

        def step(self, *args, **kwargs):
            log.append(name)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(owner, name, step)

    logged(Deadline, "apply")
    logged(http.client.HTTPConnection, "send")
    return log


class TlsThatWrapsNothing:
    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True

    def __init__(self, log=None, failure=None):
        self.log = [] if log is None else log
        self.failure = failure
        self.protocols = None
        self.hostname = None

    def set_alpn_protocols(self, protocols):
        self.protocols = protocols

    def wrap_socket(self, sock, server_hostname=None):
        self.log.append("wrap_socket")
        self.hostname = server_hostname
        if self.failure:
            raise self.failure
        return sock


@pytest.fixture
def tls_contexts(monkeypatch):
    made = []

    def make():
        made.append(TlsThatWrapsNothing())
        return made[-1]

    monkeypatch.setattr(ssl, "create_default_context", make)
    return made


@pytest.fixture
def every_address_is_the_server(server, monkeypatch):
    connect = Client._connect
    monkeypatch.setattr(
        Client,
        "_connect",
        staticmethod(
            lambda host, port, deadline: connect("127.0.0.1", server.port, deadline)
        ),
    )


@mocketize
def test_submit_samples_sends_payload(client, set_HIREFIRE_TOKEN):
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    client.submit_samples(PAYLOAD)

    request = Mocket.last_request()
    assert request.method == "POST"
    assert request.body == PAYLOAD
    assert request.headers.get("content-type") == "application/json"
    assert request.headers.get("authorization") == f"Bearer {HIREFIRE_TOKEN}"
    assert request.headers.get("user-agent") == f"hirefire-resource-python/{VERSION}"
    assert "hirefire-agent" not in request.headers
    assert "hirefire-token" not in request.headers


def test_sends_the_token_of_the_configuration_it_was_given(server):
    other = Configuration()
    other.token = "the-token-of-another-configuration"

    Client(other).submit_samples(PAYLOAD)
    Client(HireFire.configuration).submit_samples(PAYLOAD)

    assert [request.header("Authorization") for request in server.requests] == [
        "Bearer the-token-of-another-configuration",
        f"Bearer {HIREFIRE_TOKEN}",
    ]


@mocketize
def test_submit_samples_returns_the_response_of_a_rejected_token(
    client, set_HIREFIRE_TOKEN
):
    Entry.single_register(
        Entry.POST,
        INGEST_URL,
        status=401,
        headers={"HireFire-Dispatch-Frequency": "30"},
    )

    response = client.submit_samples(PAYLOAD)

    assert response.unauthorized()
    assert not response.ok()
    assert not response.too_large()
    assert response.headers.get("HireFire-Dispatch-Frequency") == "30"


@mocketize
def test_submit_samples_raises_on_server_error(client, set_HIREFIRE_TOKEN):
    Entry.single_register(Entry.POST, INGEST_URL, status=500)

    with pytest.raises(RequestError) as exc_info:
        client.submit_samples(PAYLOAD)

    assert str(exc_info.value) == "Ingest request failed with 500 status."


@mocketize
def test_submit_samples_raises_on_unexpected_status(client, set_HIREFIRE_TOKEN):
    Entry.single_register(Entry.POST, INGEST_URL, status=422)

    with pytest.raises(RequestError) as exc_info:
        client.submit_samples(PAYLOAD)

    assert str(exc_info.value) == "Ingest request failed with 422 status."


@mocketize
def test_submit_samples_returns_the_response_of_a_payload_too_large(
    client, set_HIREFIRE_TOKEN
):
    Entry.single_register(Entry.POST, INGEST_URL, status=413)

    response = client.submit_samples(PAYLOAD)

    assert response.too_large()
    assert not response.ok()
    assert not response.unauthorized()


@mocketize
def test_submit_samples_returns_the_response_of_a_success(client, set_HIREFIRE_TOKEN):
    Entry.single_register(Entry.POST, INGEST_URL, status=204)

    response = client.submit_samples(PAYLOAD)

    assert response.ok()
    assert not response.unauthorized()
    assert not response.too_large()


def test_a_header_is_read_as_its_values_joined_and_without_space_around_them():
    headers = email.message.Message()
    headers["HireFire-Lease-TTL"] = " 30 "
    headers["HireFire-Dispatch-Frequency"] = "5"
    headers["HireFire-Dispatch-Frequency"] = "7"
    response = Response(200, headers)

    assert response.header("HireFire-Lease-TTL") == "30"
    assert response.header("hirefire-dispatch-frequency") == "5, 7"
    assert response.header("HireFire-Sample-Frequency") == ""
    assert response.integer("HireFire-Lease-TTL") == 30
    assert response.integer("HireFire-Dispatch-Frequency") is None


@pytest.mark.parametrize("status", [199, 300])
def test_a_status_next_to_the_2xx_range_is_not_ok(status):
    assert not Response(status, email.message.Message()).ok()


def test_a_request_ends_at_its_timeout_when_the_server_never_answers(server):
    server.handler = lambda request: {"then": "stall"}
    client = Client(HireFire.configuration, timeout=0.3)

    elapsed = seconds_until_failure(
        lambda: client.submit_samples(PAYLOAD), "Request timed out."
    )

    assert 0.3 <= elapsed < 2
    assert client._connection is None


def test_a_lease_request_ends_at_its_timeout_when_the_server_never_answers(server):
    server.handler = lambda request: {"then": "stall"}

    elapsed = seconds_until_failure(
        lambda: Client(HireFire.configuration, timeout=0.3).request_lease("abc123"),
        "Request timed out.",
    )

    assert 0.3 <= elapsed < 2


def test_a_request_ends_at_its_timeout_when_the_response_arrives_byte_by_byte(server):
    server.handler = lambda request: {"status": 200, "body": "x" * 200, "drip": 0.02}
    client = Client(HireFire.configuration, timeout=0.3)

    elapsed = seconds_until_failure(
        lambda: client.request_lease("abc123"), "Request timed out."
    )

    assert 0.3 <= elapsed < 2
    assert client._connection is None


def test_a_request_ends_at_its_timeout_when_the_tls_handshake_stalls(
    server, monkeypatch
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")
    server.on_accept = "stall"

    elapsed = seconds_until_failure(
        lambda: Client(HireFire.configuration, timeout=0.3).submit_samples(PAYLOAD),
        "Request timed out.",
    )

    assert 0.3 <= elapsed < 2


def test_a_tls_handshake_answered_in_plain_text_is_a_network_error(server, monkeypatch):
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")
    server.on_accept = b"HTTP/1.1 400 Bad Request\r\n\r\n"
    client = Client(HireFire.configuration)

    elapsed = seconds_until_failure(
        lambda: client.submit_samples(PAYLOAD), "Network error (SSLError"
    )

    assert elapsed < 2
    assert client._connection is None


def test_a_refused_connection_is_a_network_error(server, client):
    server.stop()

    with pytest.raises(RequestError) as failure:
        client.submit_samples(PAYLOAD)

    assert "Network error (ConnectionRefusedError" in str(failure.value)


def test_a_host_that_does_not_resolve_is_a_network_error(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    def unresolvable(*args, **kwargs):
        raise socket.gaierror("name resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", unresolvable)

    with pytest.raises(RequestError) as failure:
        client.submit_samples(PAYLOAD)

    assert str(failure.value) == "Network error (gaierror: name resolution failed)."


@pytest.mark.parametrize("url", ["https://host..com", f"https://{'a' * 64}.com"])
def test_an_invalid_idna_hostname_is_a_network_error(
    url, client, set_HIREFIRE_TOKEN, monkeypatch
):
    calls = []

    def encode_idna(host, *_args, **_kwargs):
        calls.append(host)
        host.encode("idna")
        pytest.fail("expected IDNA encoding to fail")

    monkeypatch.setenv("HIREFIRE_DATA_URL", url)
    monkeypatch.setattr(socket, "getaddrinfo", encode_idna)

    with pytest.raises(RequestError) as failure:
        client.submit_samples(PAYLOAD)

    assert str(failure.value).startswith(
        ("Network error (UnicodeError:", "Network error (UnicodeEncodeError:")
    )
    assert len(calls) == 1
    assert client._connection is None


def test_unicode_error_on_a_kept_connection_is_wrapped_without_retrying(
    server, client, monkeypatch
):
    client.submit_samples("[]")
    kept = client._connection

    def raise_unicode_error():
        raise UnicodeError("invalid label")

    monkeypatch.setattr(kept, "getresponse", raise_unicode_error)

    with pytest.raises(RequestError) as failure:
        client.submit_samples("[]")

    assert str(failure.value) == "Network error (UnicodeError: invalid label)."
    assert server.accepted == 1
    assert client._connection is None


def test_a_host_without_an_address_is_a_network_error(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])

    with pytest.raises(RequestError) as failure:
        client.submit_samples(PAYLOAD)

    assert str(failure.value) == (
        "Network error (OSError: No address found for data.hirefire.io.)."
    )


def test_connects_to_the_next_address_when_the_first_refuses(
    server, client, allow_network, monkeypatch
):
    refusing = ("127.0.0.1", closed_port())
    allow_network(refusing)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)
            for address in (refusing, server.address)
        ],
    )

    assert client.submit_samples(PAYLOAD).ok()
    assert server.accepted == 1


def test_falls_back_to_ipv4_when_creating_an_ipv6_socket_fails(
    server, client, monkeypatch
):
    real_socket = socket.socket

    def without_ipv6(family, kind, protocol):
        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported")
        return real_socket(family, kind, protocol)

    namespace = SimpleNamespace(**vars(socket))
    namespace.socket = without_ipv6
    namespace.getaddrinfo = lambda *args, **kwargs: [
        (
            socket.AF_INET6,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("::1", server.port, 0, 0),
        ),
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            server.address,
        ),
    ]
    monkeypatch.setattr(client_module, "socket", namespace)

    assert client.submit_samples(PAYLOAD).ok()
    assert server.accepted == 1


def test_the_time_spent_on_an_address_that_refuses_counts_against_the_timeout(
    server, allow_network, monkeypatch
):
    refusing = ("127.0.0.1", closed_port())
    allow_network(refusing)
    connect = socket.socket.connect

    def slow_to_refuse(self, address):
        if address == refusing:
            time.sleep(0.4)
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", slow_to_refuse)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)
            for address in (refusing, server.address)
        ],
    )

    with pytest.raises(RequestError) as failure:
        Client(HireFire.configuration, timeout=0.3).submit_samples(PAYLOAD)

    assert str(failure.value) == "Request timed out."
    assert server.accepted == 0


def test_a_response_that_is_not_http_is_a_network_error(server, client):
    server.handler = lambda request: {"raw": b"garbage\r\n\r\n", "after": "close"}

    with pytest.raises(RequestError) as failure:
        client.submit_samples(PAYLOAD)

    assert "Network error (BadStatusLine" in str(failure.value)
    assert client._connection is None


def test_a_response_that_announces_a_body_over_the_limit_fails_before_it_is_read(
    server, client
):
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {Client.MAX_BODY_BYTES + 1}\r\n\r\n"
    server.handler = lambda request: {"raw": head.encode(), "after": "stall"}

    elapsed = seconds_until_failure(
        lambda: client.request_lease("abc123"),
        "Response body exceeded 131072 bytes (status 200).",
    )

    assert elapsed < 2
    assert client._connection is None


def test_a_response_without_a_length_fails_once_it_passes_the_limit(server, client):
    chunk = b"10000\r\n" + b"x" * 65_536 + b"\r\n"
    head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    server.handler = lambda request: {"raw": head + chunk * 3, "after": "stall"}

    elapsed = seconds_until_failure(
        lambda: client.request_lease("abc123"),
        "Response body exceeded 131072 bytes (status 200).",
    )

    assert elapsed < 2
    assert client._connection is None


def test_a_body_of_exactly_the_limit_is_returned_and_the_connection_is_kept(
    server, client
):
    body = "x" * Client.MAX_BODY_BYTES
    server.handler = lambda request: {"status": 200, "body": body}

    assert client.request_lease("abc123").body == body
    assert client.request_lease("abc123").body == body
    assert server.accepted == 1


def test_a_chunked_body_under_the_limit_is_returned(server, client):
    head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    server.handler = lambda request: {"raw": head + b"3\r\nabc\r\n0\r\n\r\n"}

    assert client.request_lease("abc123").body == "abc"
    assert client.request_lease("abc123").body == "abc"
    assert server.accepted == 1


def test_a_body_cut_short_is_a_network_error(server, client):
    cut = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    server.handler = lambda request: {"raw": cut, "after": "close"}

    with pytest.raises(RequestError) as failure:
        client.request_lease("abc123")

    assert "Network error (IncompleteRead" in str(failure.value)
    assert client._connection is None


def test_sends_a_payload_larger_than_one_write_in_full(server, client):
    payload = "[" + "1," * 40_000 + "1]"

    assert client.submit_samples(payload).ok()
    assert server.requests[0].body == payload
    assert server.requests[0].header("Content-Length") == str(len(payload))


def test_reuses_a_single_connection_across_requests(server, client):
    client.submit_samples("[]")
    client.submit_samples("[]")

    assert server.accepted == 1
    assert len(server.requests) == 2


@pytest.mark.parametrize("ending", ["close", "reset"])
def test_reconnects_and_retries_once_when_the_server_ended_the_kept_connection(
    server, client, ending
):
    replies(server, {"status": 200, "after": ending})
    client.submit_samples("[]")

    assert client.submit_samples("[]").ok()
    assert server.accepted == 2
    assert len(server.requests) == 2


def test_reconnects_and_retries_once_on_a_garbled_response_from_a_kept_connection(
    server, client
):
    garbled = {"raw": b"garbage\r\n\r\n", "after": "close"}
    replies(server, {"status": 200}, garbled)
    client.submit_samples("[]")

    assert client.submit_samples("[]").ok()
    assert server.accepted == 2
    assert len(server.requests) == 3


def test_reconnects_and_retries_once_on_a_body_cut_short_on_a_kept_connection(
    server, client
):
    cut = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    replies(server, {"status": 200}, {"raw": cut, "after": "close"})
    client.submit_samples("[]")

    assert client.submit_samples("[]").ok()
    assert server.accepted == 2
    assert len(server.requests) == 3


def test_does_not_retry_a_failure_on_a_new_connection(server, client):
    server.on_accept = "reset"

    with pytest.raises(RequestError) as failure:
        client.submit_samples("[]")

    assert "Network error" in str(failure.value)
    assert server.accepted == 1


def test_reconnects_and_retries_once_on_ssl_eof_from_a_kept_connection(
    server, client, monkeypatch
):
    client.submit_samples("[]")
    kept = client._connection
    original_getresponse = kept.getresponse

    def raise_eof():
        raise ssl.SSLEOFError("EOF occurred in violation of protocol")

    monkeypatch.setattr(kept, "getresponse", raise_eof)

    assert client.submit_samples("[]").ok()
    assert server.accepted == 2
    assert original_getresponse is not None


def test_does_not_retry_ssl_eof_on_a_new_connection(server, client, monkeypatch):
    def raise_eof(_self, _uri, _deadline):
        raise ssl.SSLEOFError("EOF occurred in violation of protocol")

    monkeypatch.setattr(Client, "_open", raise_eof)

    with pytest.raises(RequestError, match="SSLEOFError"):
        client.submit_samples("[]")


def test_reusable_requires_a_matching_url_scheme(
    server, client, tls_contexts, monkeypatch
):
    from urllib.parse import urlparse

    client.submit_samples("[]")
    assert client._reusable(urlparse(f"http://127.0.0.1:{server.port}"))
    assert not client._reusable(urlparse(f"https://127.0.0.1:{server.port}"))

    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")
    client.submit_samples("[]")

    assert server.accepted == 2
    assert isinstance(client._connection, http.client.HTTPSConnection)
    assert client._reusable(urlparse(f"https://127.0.0.1:{server.port}"))
    assert not client._reusable(urlparse(f"http://127.0.0.1:{server.port}"))


def test_retries_a_kept_connection_only_once(server, client):
    replies(server, {"status": 200, "after": "close"})
    client.submit_samples("[]")
    server.on_accept = "reset"

    with pytest.raises(RequestError):
        client.submit_samples("[]")

    assert server.accepted == 2


def test_a_retry_shares_the_timeout_of_its_request(server):
    replies(
        server,
        {"status": 200},
        {"delay": 0.35, "then": "close"},
        {"then": "stall"},
    )
    client = Client(HireFire.configuration, timeout=0.5)
    client.submit_samples("[]")

    elapsed = seconds_until_failure(
        lambda: client.submit_samples("[]"), "Request timed out."
    )

    assert server.accepted == 2
    assert 0.45 <= elapsed < 0.75


def test_opens_a_fresh_connection_in_a_forked_child(server, client):
    client.submit_samples("[]")
    inherited = client._connection

    client._owner_pid = os.getpid() - 1

    client.submit_samples("[]")

    assert client._connection is not inherited
    assert client._owner_pid == os.getpid()
    assert server.accepted == 2


@mocketize
def test_close_finishes_and_clears_the_persistent_connection(
    client, set_HIREFIRE_TOKEN
):
    Entry.single_register(Entry.POST, INGEST_URL, status=200)
    client.submit_samples("[]")
    assert client._connection is not None

    client.close()

    assert client._connection is None


def test_close_is_safe_without_a_connection(client):
    client.close()

    assert client._connection is None


def test_close_swallows_a_failing_connection_shutdown(client):
    class FailingConnection:
        def close(self):
            raise OSError("already closed")

    client._connection = FailingConnection()
    client._owner_pid = os.getpid()

    client.close()

    assert client._connection is None


@mocketize
def test_request_lease_sends_process_id(client, set_HIREFIRE_TOKEN):
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "false",
            "HireFire-Sample-Frequency": "15",
        },
    )

    client.request_lease("abc123")

    request = Mocket.last_request()
    assert request.headers.get("authorization") == f"Bearer {HIREFIRE_TOKEN}"
    assert request.headers.get("user-agent") == f"hirefire-resource-python/{VERSION}"
    assert "hirefire-agent" not in request.headers
    assert "hirefire-token" not in request.headers
    assert request.headers.get("hirefire-process-id") == "abc123"


def test_raises_without_token(client):
    with pytest.raises(RequestError) as exc_info:
        client.submit_samples("[]")

    assert "HIREFIRE_TOKEN" in str(exc_info.value)


def test_raises_with_empty_token(client, monkeypatch):
    monkeypatch.setenv("HIREFIRE_TOKEN", "")

    with pytest.raises(RequestError) as exc_info:
        client.submit_samples("[]")

    assert "HIREFIRE_TOKEN" in str(exc_info.value)


@mocketize
@pytest.mark.parametrize(
    "token",
    [
        "s3cr3t-token\nX-Injected: 1",
        "s3cr3t-token\r\nX-Injected: 1",
        "s3cr3t-token\x00",
        "s3cr3t\ttoken",
        "s3cr3t-tok\u00e9n",
        "s3cr3t-tok\u20acn",
    ],
)
def test_a_token_that_is_not_printable_ascii_fails_the_request_without_being_named(
    token, client
):
    HireFire.configuration.token = token

    for call in (
        lambda: client.submit_samples("[]"),
        lambda: client.request_lease("a"),
    ):
        with pytest.raises(RequestError) as failure:
            call()
        assert str(failure.value) == (
            "HireFire token holds a character that is not printable ASCII. "
            "Check HIREFIRE_TOKEN or config.token."
        )

    assert Mocket.request_list() == []


@mocketize
@pytest.mark.parametrize("value", ["", "   "])
def test_blank_data_url_falls_back_to_default(value, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("HIREFIRE_DATA_URL", value)
    Entry.single_register(Entry.POST, INGEST_URL, status=200)

    Client(HireFire.configuration).submit_samples(PAYLOAD)

    assert Mocket.last_request().headers.get("host") == "data.hirefire.io"


@mocketize
def test_whitespace_padded_data_url_is_stripped(set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("HIREFIRE_DATA_URL", "  https://custom.hirefire.io/path/  ")
    Entry.single_register(
        Entry.POST, "https://custom.hirefire.io/path/metrics/ingest", status=200
    )

    Client(HireFire.configuration).submit_samples(PAYLOAD)

    assert Mocket.last_request().headers.get("host") == "custom.hirefire.io"
    assert Mocket.last_request().path == "/path/metrics/ingest"


@mocketize
def test_a_plain_http_data_url_on_another_host_warns_once_that_the_token_is_sent_in_clear_text(
    client, set_HIREFIRE_TOKEN, monkeypatch, caplog
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", "http://collector.example.com:8080")
    for endpoint in ("ingest", "lease"):
        Entry.single_register(
            Entry.POST,
            f"http://collector.example.com:8080/metrics/{endpoint}",
            status=200,
        )

    client.submit_samples("[]")
    client.request_lease("abc123")
    Client(HireFire.configuration).submit_samples("[]")

    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] HIREFIRE_DATA_URL uses http, so the HireFire token is sent to "
        "collector.example.com in clear text. Use an https URL."
    ]
    assert caplog.records[0].levelname == "WARNING"


@mocketize
@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:9999",
        "http://127.0.0.1:9999",
        "http://[::1]:9999",
        "https://collector.example.com",
    ],
)
def test_a_plain_http_data_url_on_this_host_and_an_https_url_do_not_warn(
    url, set_HIREFIRE_TOKEN, monkeypatch, caplog
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", url)
    Entry.single_register(Entry.POST, f"{url}/metrics/ingest", status=200)

    Client(HireFire.configuration).submit_samples("[]")

    assert Mocket.last_request().method == "POST"
    assert caplog.records == []


@pytest.mark.parametrize(
    "url",
    [
        "collector.example.com",
        "collector.example.com:8080",
        "ftp://collector.example.com",
        "https://",
        "ht tp://collector.example.com",
        "https://collector.example .com",
        "//collector.example.com",
        "https://collector.example.com:port",
        "https://[::1",
        "https://collector.example.com\nx",
        "https://collect\u00f6r.example.com",
        "/",
        "///",
        "  /  ",
    ],
)
def test_a_data_url_that_is_not_an_http_url_with_a_host_fails_the_request_with_a_reason(
    url, client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", url)

    for call in (
        lambda: client.submit_samples("[]"),
        lambda: client.request_lease("a"),
    ):
        with pytest.raises(RequestError) as failure:
            call()
        assert (
            str(failure.value)
            == "HIREFIRE_DATA_URL must be an http or https URL with a host."
        )


@mocketize
@pytest.mark.parametrize(
    ("data_url", "expected_url", "expected_host", "expected_path"),
    [
        (
            "https://custom.hirefire.io",
            "https://custom.hirefire.io/metrics/ingest",
            "custom.hirefire.io",
            "/metrics/ingest",
        ),
        (
            "http://localhost:9999",
            "http://localhost:9999/metrics/ingest",
            "localhost:9999",
            "/metrics/ingest",
        ),
        (
            "https://custom.hirefire.io/prefix/",
            "https://custom.hirefire.io/prefix/metrics/ingest",
            "custom.hirefire.io",
            "/prefix/metrics/ingest",
        ),
        (
            "https://custom.hirefire.io/prefix",
            "https://custom.hirefire.io/prefix/metrics/ingest",
            "custom.hirefire.io",
            "/prefix/metrics/ingest",
        ),
    ],
)
def test_custom_data_url_variants(
    data_url,
    expected_url,
    expected_host,
    expected_path,
    set_HIREFIRE_TOKEN,
    monkeypatch,
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", data_url)
    Entry.single_register(Entry.POST, expected_url, status=200)

    Client(HireFire.configuration).submit_samples(PAYLOAD)

    request = Mocket.last_request()
    assert request.headers.get("host") == expected_host
    assert request.path == expected_path


@mocketize
def test_request_lease_returns_response_body(client, set_HIREFIRE_TOKEN):
    body = '{"version":1,"job_queues":[]}'
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={"HireFire-Lease-Granted": "true"},
        body=body,
    )
    response = client.request_lease("pid-1")
    assert response.body == body


def test_a_deadline_that_has_just_passed_times_out_before_it_touches_the_socket(
    monkeypatch,
):
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    deadline = Deadline(5)
    clock[0] = 105.0

    with pytest.raises(TimeoutError):
        deadline.apply(None)


def test_closing_the_reader_of_a_response_closes_the_file_it_reads():
    file = io.BytesIO(b"")
    reader = DeadlineReader(file, None, None)

    reader.close()

    assert file.closed
    assert reader.closed


def test_every_write_of_a_request_on_a_kept_connection_gets_the_time_that_is_left(
    server, client, steps
):
    payload = "[" + "1," * 20_000 + "1]"
    client.submit_samples(payload)
    steps.clear()

    client.submit_samples(payload)

    assert steps[:8] == ["apply", "send"] * 4


def test_a_tls_connection_asks_for_http_1_1_and_gets_the_time_left_for_its_handshake(
    server, client, steps, monkeypatch
):
    tls = TlsThatWrapsNothing(steps)
    monkeypatch.setattr(ssl, "create_default_context", lambda: tls)
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    assert client.submit_samples("[]").ok()

    assert tls.protocols == ["http/1.1"]
    assert tls.hostname == "127.0.0.1"
    assert steps[:3] == ["apply", "apply", "wrap_socket"]


def test_a_socket_whose_tls_handshake_fails_is_closed(
    server, client, sockets, monkeypatch
):
    tls = TlsThatWrapsNothing(failure=ssl.SSLError("handshake failed"))
    monkeypatch.setattr(ssl, "create_default_context", lambda: tls)
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    with pytest.raises(RequestError, match="SSLError"):
        client.submit_samples("[]")

    assert [sock.fileno() for sock in sockets] == [-1]


def test_a_deadline_expired_while_waiting_for_fork_guard_skips_the_tls_handshake(
    server, client, sockets, monkeypatch
):
    tls = TlsThatWrapsNothing()
    clock = [1000.0]

    class Guard:
        def __enter__(self):
            if sockets:
                clock[0] += Client.TIMEOUT + 1

        def __exit__(self, *_exc):
            pass

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ssl, "create_default_context", lambda: tls)
    monkeypatch.setattr(client_module.fork_guard, "held", Guard)
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    with pytest.raises(RequestError, match="Request timed out."):
        client.submit_samples("[]")

    assert tls.log == []
    assert [sock.fileno() for sock in sockets] == [-1]


def test_a_connection_is_opened_with_the_delay_of_small_writes_off(
    server, client, sockets
):
    client.submit_samples("[]")

    assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in sockets[0].options


def test_a_socket_that_could_not_connect_is_closed(
    client, sockets, set_HIREFIRE_TOKEN, monkeypatch, allow_network
):
    port = closed_port()
    allow_network(("127.0.0.1", port))
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"http://127.0.0.1:{port}")

    with pytest.raises(RequestError):
        client.submit_samples("[]")

    assert [sock.fileno() for sock in sockets] == [-1]


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_data_url_without_a_port_keeps_its_connection(
    server, client, every_address_is_the_server, monkeypatch, scheme
):
    monkeypatch.setattr(ssl, "create_default_context", TlsThatWrapsNothing)
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"{scheme}://localhost")

    client.submit_samples("[]")
    client.submit_samples("[]")

    assert server.accepted == 1
    assert len(server.requests) == 2


@pytest.mark.parametrize(
    ("url", "expected_host", "expected_port", "expected_header"),
    [
        ("http://[::1]", "::1", 80, "[::1]"),
        ("https://[::1]", "::1", 443, "[::1]"),
        ("http://[2001:db8::abcd]", "2001:db8::abcd", 80, "[2001:db8::abcd]"),
        ("https://[2001:db8::abcd]", "2001:db8::abcd", 443, "[2001:db8::abcd]"),
    ],
)
def test_an_ipv6_data_url_without_a_port_connects_and_keeps_its_connection(
    server,
    client,
    monkeypatch,
    url,
    expected_host,
    expected_port,
    expected_header,
):
    connect = Client._connect
    seen = []

    def record_connect(host, port, deadline):
        seen.append((host, port))
        return connect("127.0.0.1", server.port, deadline)

    monkeypatch.setattr(ssl, "create_default_context", TlsThatWrapsNothing)
    monkeypatch.setattr(Client, "_connect", staticmethod(record_connect))
    monkeypatch.setenv("HIREFIRE_DATA_URL", url)

    client.submit_samples("[]")
    client.submit_samples("[]")

    assert seen == [(expected_host, expected_port)]
    assert server.accepted == 1
    assert len(server.requests) == 2
    assert server.requests[0].header("Host") == expected_header


def test_a_kept_connection_is_reused_for_the_whole_keep_alive_time_and_not_after(
    server, client, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    client.submit_samples("[]")

    clock[0] += 60
    client.submit_samples("[]")
    assert server.accepted == 1

    clock[0] += 60.5
    client.submit_samples("[]")
    assert server.accepted == 2


def test_a_connection_past_its_keep_alive_time_is_closed_before_the_next_is_opened(
    server, client, sockets
):
    client.submit_samples("[]")
    client._last_used_at -= Client.KEEP_ALIVE_TIMEOUT + 1

    client.submit_samples("[]")

    assert [sock.fileno() == -1 for sock in sockets] == [True, False]


def test_close_closes_the_socket_of_the_kept_connection(server, client, sockets):
    client.submit_samples("[]")

    client.close()

    assert [sock.fileno() for sock in sockets] == [-1]


def test_a_request_in_a_forked_child_closes_the_descriptor_it_inherited(server, client):
    client.submit_samples("[]")
    client._owner_pid = os.getpid() - 1

    client.submit_samples("[]")

    wait_until(lambda: server.open_sockets == 1)
    assert server.accepted == 2


def test_discarding_an_inherited_connection_closes_its_descriptor(server, client):
    client.submit_samples("[]")
    assert server.open_sockets == 1

    client.discard_inherited()

    wait_until(lambda: server.open_sockets == 0)
    assert client._connection is None


def test_discarding_an_inherited_connection_replaces_a_lock_another_thread_held(
    client,
):
    held = client._mutex
    held.acquire()

    client.discard_inherited()

    assert client._mutex is not held
    client.close()


def test_prepare_loads_the_idna_codec_once_and_makes_the_tls_context_of_the_connections(
    server, client, tls_contexts, monkeypatch
):
    looked_up = []
    monkeypatch.setattr(Client, "_prepared", False)
    monkeypatch.setattr(
        client_module, "codecs", SimpleNamespace(lookup=looked_up.append)
    )
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    Client.prepare()
    Client.prepare()
    made_by_prepare = len(tls_contexts)
    client.submit_samples("[]")
    client.close()
    client.submit_samples("[]")

    assert looked_up == ["idna"]
    assert made_by_prepare == 1
    assert len(tls_contexts) == 1
    assert tls_contexts[0].protocols == ["http/1.1"]
    assert tls_contexts[0].log == ["wrap_socket", "wrap_socket"]


def test_prepare_leaves_a_tls_failure_to_the_first_request(
    server, client, tls_contexts, monkeypatch
):
    def fail():
        raise ssl.SSLError("no certificates")

    monkeypatch.setattr(Client, "_prepared", False)
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    with monkeypatch.context() as patch:
        patch.setattr(ssl, "create_default_context", fail)
        Client.prepare()
    Client.prepare()
    made_by_prepare = len(tls_contexts)
    client.submit_samples("[]")

    assert Client._prepared
    assert made_by_prepare == 0
    assert [context.log for context in tls_contexts] == [["wrap_socket"]]


def test_prepare_holds_fork_guard_and_marks_prepared_after_completion(
    tls_contexts, monkeypatch
):
    events = []
    monkeypatch.setattr(Client, "_prepared", False)

    class Guard:
        def __enter__(self):
            events.append(("enter", Client._prepared))

        def __exit__(self, *_exc):
            events.append(("exit", Client._prepared))

    original_tls = Client._tls_context

    def tracked_tls():
        events.append(("tls", Client._prepared))
        return original_tls()

    monkeypatch.setattr(client_module.fork_guard, "held", Guard)
    monkeypatch.setattr(Client, "_tls_context", classmethod(lambda cls: tracked_tls()))

    Client.prepare()

    assert events == [("enter", False), ("tls", False), ("exit", True)]
    assert Client._prepared is True


def test_prepare_makes_no_tls_context_in_a_child_of_the_process_that_prepared(
    tls_contexts, monkeypatch
):
    inherited = TlsThatWrapsNothing()
    monkeypatch.setattr(Client, "_prepared", True)
    monkeypatch.setattr(Client, "_tls", (os.getpid() + 1, inherited))

    Client.prepare()

    assert tls_contexts == []
    assert Client._tls == (os.getpid() + 1, inherited)


def test_a_new_process_prepares_its_client_on_the_first_call():
    script = (
        "from hirefire_resource.client import Client\n"
        "Client.prepare()\n"
        "print(Client._tls is not None)\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )

    assert result.stdout == "True\n"


def test_a_connection_opened_after_a_dropped_one_makes_no_further_tls_context(
    server, client, tls_contexts, monkeypatch
):
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    client.submit_samples("[]")
    client.close()
    client.submit_samples("[]")
    other = Client(client._configuration)
    other.submit_samples("[]")

    assert server.accepted == 3
    assert len(tls_contexts) == 1
    assert tls_contexts[0].protocols == ["http/1.1"]
    assert tls_contexts[0].log == ["wrap_socket"] * 3


def test_a_tls_context_that_another_process_made_is_left_alone_and_one_is_made_once(
    server, client, tls_contexts, monkeypatch
):
    inherited = TlsThatWrapsNothing()
    monkeypatch.setattr(Client, "_tls", (os.getpid() + 1, inherited))
    monkeypatch.setenv("HIREFIRE_DATA_URL", f"https://127.0.0.1:{server.port}")

    client.submit_samples("[]")
    client.close()
    client.submit_samples("[]")

    assert inherited.log == []
    assert inherited.protocols is None
    assert len(tls_contexts) == 1
    assert tls_contexts[0].protocols == ["http/1.1"]
    assert tls_contexts[0].log == ["wrap_socket", "wrap_socket"]
    assert Client._tls == (os.getpid(), tls_contexts[0])


def test_http_connection_debuglevel_does_not_break_requests_or_leak_token(
    server, client, monkeypatch, capsys
):
    monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)

    assert client.submit_samples("[]").ok()
    assert client.request_lease("abc123").ok()
    assert HIREFIRE_TOKEN not in capsys.readouterr().out


def test_deadline_response_accepts_positional_debuglevel():
    left, right = socket.socketpair()
    try:
        response = client_module.DeadlineResponse(left, 1, deadline=Deadline(1))
        response.close()
    finally:
        left.close()
        right.close()
