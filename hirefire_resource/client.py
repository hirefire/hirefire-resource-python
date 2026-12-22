import codecs
import http.client
import io
import os
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from email.message import Message
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import ParseResult, urlparse

from hirefire_resource import env, fork_guard
from hirefire_resource.errors import RequestError
from hirefire_resource.version import VERSION

if TYPE_CHECKING:
    from hirefire_resource.configuration import Configuration

DEFAULT_URL = "https://data.hirefire.io"
USER_AGENT = f"hirefire-resource-python/{VERSION}"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


@dataclass
class Response:
    status: int
    headers: Message
    body: str = ""

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def unauthorized(self) -> bool:
        return self.status == 401

    def too_large(self) -> bool:
        return self.status == 413

    def header(self, name: str) -> str:
        values = self.headers.get_all(name) or []
        return ", ".join(str(value) for value in values).strip()

    def integer(self, name: str) -> int | None:
        text = self.header(name)
        if not (text.isascii() and text.isdigit()):
            return None
        try:
            value = int(text)
        except ValueError:
            return None
        return value if value > 0 else None


class Deadline:
    def __init__(self, seconds: float) -> None:
        self._expires_at = time.monotonic() + seconds

    def apply(self, sock: socket.socket) -> None:
        remaining = self._expires_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out")
        sock.settimeout(remaining)


class DeadlineReader(io.RawIOBase):
    def __init__(self, file: Any, sock: socket.socket, deadline: Deadline) -> None:
        self._file = file
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self._deadline.apply(self._sock)
        data = self._file.read1(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def close(self) -> None:
        self._file.close()
        super().close()


class DeadlineResponse(http.client.HTTPResponse):
    def __init__(
        self, sock: socket.socket, *args: Any, deadline: Deadline, **options: Any
    ) -> None:
        super().__init__(sock, *args, **options)
        self.fp = io.BufferedReader(DeadlineReader(self.fp, sock, deadline))


STALE_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.IncompleteRead,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
)


class Client:
    TIMEOUT = 5
    MAX_BODY_BYTES = 131_072
    SEND_BYTES = 16_384
    KEEP_ALIVE_TIMEOUT = 60
    _prepared = False
    _tls: tuple[int, ssl.SSLContext] | None = None

    @classmethod
    def prepare(cls) -> None:
        if cls._prepared:
            return
        with fork_guard.held():
            if cls._prepared:
                return
            try:
                codecs.lookup("idna")
                cls._tls_context()
            except Exception:
                pass
            cls._prepared = True

    @classmethod
    def _tls_context(cls) -> ssl.SSLContext:
        kept = cls._tls
        if kept is not None and kept[0] == os.getpid():
            return kept[1]
        context = ssl.create_default_context()
        context.set_alpn_protocols(["http/1.1"])
        cls._tls = (os.getpid(), context)
        return context

    def __init__(
        self, configuration: "Configuration", timeout: float = TIMEOUT
    ) -> None:
        self._configuration = configuration
        self._timeout = timeout
        self._mutex = threading.Lock()
        self._connection: http.client.HTTPConnection | None = None
        self._owner_pid: int | None = None
        self._last_used_at: float | None = None

    def submit_samples(self, body: str) -> Response:
        token = self._require_token()
        response = self._execute(
            "/metrics/ingest",
            body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )

        if response.ok() or response.unauthorized() or response.too_large():
            return response
        raise RequestError(f"Ingest request failed with {response.status} status.")

    def request_lease(self, process_id: str) -> Response:
        token = self._require_token()
        return self._execute(
            "/metrics/lease",
            "",
            {
                "Authorization": f"Bearer {token}",
                "HireFire-Process-ID": process_id,
            },
        )

    def close(self) -> None:
        with self._mutex:
            self._reset_connection()

    def discard_inherited(self) -> None:
        self._mutex = threading.Lock()
        connection = self._connection
        self._connection = None
        self._owner_pid = None
        self._last_used_at = None
        if connection is not None:
            self._abandon_inherited_connection(connection)

    def _execute(self, endpoint: str, body: str, headers: dict[str, str]) -> Response:
        uri = self._base_url()
        path = uri.path.rstrip("/") + endpoint
        payload = body.encode("utf-8")

        with self._mutex:
            try:
                return self._perform(uri, path, payload, headers)
            except TimeoutError as error:
                self._reset_connection()
                raise RequestError("Request timed out.") from error
            except RequestError:
                self._reset_connection()
                raise

    def _perform(
        self, uri: ParseResult, path: str, payload: bytes, headers: dict[str, str]
    ) -> Response:
        deadline = Deadline(self._timeout)
        while True:
            reused = self._reusable(uri)
            try:
                connection = self._connection_for(uri, deadline)
                self._send(connection, path, payload, headers, deadline)
                response = connection.getresponse()
                try:
                    body = self._read_body(response)
                finally:
                    response.close()
                self._last_used_at = time.monotonic()
                return Response(
                    response.status, response.headers, body.decode("utf-8", "replace")
                )
            except TimeoutError:
                raise
            except (http.client.HTTPException, OSError, UnicodeError) as error:
                self._reset_connection()
                if reused and isinstance(error, STALE_CONNECTION_ERRORS):
                    continue
                raise RequestError(
                    f"Network error ({type(error).__name__}: {error})."
                ) from error

    def _send(
        self,
        connection: http.client.HTTPConnection,
        path: str,
        payload: bytes,
        headers: dict[str, str],
        deadline: Deadline,
    ) -> None:
        connection.response_class = partial(DeadlineResponse, deadline=deadline)  # type: ignore[assignment]
        connection.putrequest("POST", path)
        connection.putheader("User-Agent", USER_AGENT)
        connection.putheader("Content-Length", str(len(payload)))
        for name, value in headers.items():
            connection.putheader(name, value)
        deadline.apply(connection.sock)
        connection.endheaders()
        for start in range(0, len(payload), self.SEND_BYTES):
            deadline.apply(connection.sock)
            connection.send(payload[start : start + self.SEND_BYTES])

    def _read_body(self, response: http.client.HTTPResponse) -> bytes:
        announced = response.length or 0
        body = b""
        if announced <= self.MAX_BODY_BYTES:
            body = response.read(self.MAX_BODY_BYTES + 1)
        if announced > self.MAX_BODY_BYTES or len(body) > self.MAX_BODY_BYTES:
            raise RequestError(
                f"Response body exceeded {self.MAX_BODY_BYTES} bytes "
                f"(status {response.status})."
            )
        if response.length:
            raise http.client.IncompleteRead(body, response.length)
        return body

    def _connection_for(
        self, uri: ParseResult, deadline: Deadline
    ) -> http.client.HTTPConnection:
        if self._reusable(uri):
            return cast(http.client.HTTPConnection, self._connection)

        self._reset_connection()
        self._connection = self._open(uri, deadline)
        self._owner_pid = os.getpid()
        return self._connection

    def _open(self, uri: ParseResult, deadline: Deadline) -> http.client.HTTPConnection:
        host = cast(str, uri.hostname)
        port = uri.port or (443 if uri.scheme == "https" else 80)
        context = None
        connection: http.client.HTTPConnection
        if uri.scheme == "https":
            with fork_guard.held():
                context = self._tls_context()
            connection = http.client.HTTPSConnection(host, port, context=context)
        else:
            connection = http.client.HTTPConnection(host, port)
        connection.auto_open = 0
        connection.set_debuglevel(0)

        sock = self._connect(connection.host, connection.port, deadline)
        if context is not None:
            try:
                with fork_guard.held():
                    deadline.apply(sock)
                    sock = context.wrap_socket(sock, server_hostname=host)
            except BaseException:
                sock.close()
                raise
        connection.sock = sock
        return connection

    @staticmethod
    def _connect(host: str, port: int, deadline: Deadline) -> socket.socket:
        with fork_guard.held():
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        failure = OSError(f"No address found for {host}.")
        for family, kind, protocol, _name, address in addresses:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, kind, protocol)
                deadline.apply(sock)
                sock.connect(address)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return sock
            except OSError as error:
                if sock is not None:
                    sock.close()
                failure = error
        raise failure

    def _reusable(self, uri: ParseResult) -> bool:
        connection = self._connection
        if connection is None or connection.sock is None:
            return False

        if self._last_used_at is None or (
            time.monotonic() - self._last_used_at > self.KEEP_ALIVE_TIMEOUT
        ):
            return False

        default_port = 443 if uri.scheme == "https" else 80
        return (
            self._owner_pid == os.getpid()
            and isinstance(connection, http.client.HTTPSConnection)
            == (uri.scheme == "https")
            and connection.host == uri.hostname
            and connection.port == (uri.port or default_port)
        )

    def _reset_connection(self) -> None:
        connection = self._connection
        owner_pid = self._owner_pid
        self._connection = None
        self._owner_pid = None
        self._last_used_at = None
        if connection is None:
            return
        if owner_pid != os.getpid():
            self._abandon_inherited_connection(connection)
            return
        try:
            connection.close()
        except OSError:
            pass

    @staticmethod
    def _abandon_inherited_connection(connection: http.client.HTTPConnection) -> None:
        sock = connection.sock
        if sock is None:
            return
        try:
            os.close(sock.detach())
        except OSError:
            pass

    def _base_url(self) -> ParseResult:
        raw = env.get("HIREFIRE_DATA_URL")
        url = DEFAULT_URL if raw is None else raw.rstrip("/")
        uri = self._parse_http_url(url)
        if uri is None:
            raise RequestError(
                "HIREFIRE_DATA_URL must be an http or https URL with a host."
            )

        if uri.scheme == "http" and uri.hostname not in LOCAL_HOSTS:
            self._configuration.warn_plain_http_data_url_once(uri.hostname)
        return uri

    @staticmethod
    def _parse_http_url(url: str) -> ParseResult | None:
        if not (url.isascii() and url.isprintable()) or " " in url:
            return None
        try:
            uri = urlparse(url)
            _ = uri.port
        except ValueError:
            return None
        return uri if uri.scheme in ("http", "https") and uri.hostname else None

    def _require_token(self) -> str:
        token = self._configuration.token
        if not token:
            raise RequestError(
                "HireFire token is not set. "
                "Set HIREFIRE_TOKEN or config.token to enable metric dispatch."
            )
        if not (token.isascii() and token.isprintable()):
            raise RequestError(
                "HireFire token holds a character that is not printable ASCII. "
                "Check HIREFIRE_TOKEN or config.token."
            )
        return token
