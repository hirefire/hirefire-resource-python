import logging
import os
import socket
import sys
import threading
import time

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

try:
    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY="dummy-secret-key",
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
        )
        django.setup()
except ImportError:
    pass


def _load_worktree_env():
    path = os.path.join(os.path.dirname(__file__), os.pardir, ".env")
    if not os.path.exists(path):
        return
    with open(path) as env_file:
        for line in env_file:
            entry = line.strip()
            if not entry or entry.startswith("#") or "=" not in entry:
                continue
            key, value = entry.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_worktree_env()


def _give_mocket_sockets_a_detach():
    try:
        from mocket.socket import MocketSocket
    except ImportError:
        return
    if not hasattr(MocketSocket, "detach"):
        MocketSocket.detach = lambda self: os.open(os.devnull, os.O_RDONLY)


_give_mocket_sockets_a_detach()

_HIREFIRE_ENV = [
    "HIREFIRE_TOKEN",
    "HIREFIRE_DATA_URL",
    "HIREFIRE_VERBOSE",
    "HIREFIRE_SERVICE_NAME",
    "HIREFIRE_CELERY_BROKER_URL",
    "HIREFIRE_RQ_URL",
    "HIREFIRE_DRAMATIQ_URL",
    "HIREFIRE_DRAMATIQ_NAMESPACE",
    "DYNO",
    "RENDER_SERVICE_NAME",
    "RENDER_SERVICE_TYPE",
    "RENDER",
    "RENDER_CPU_COUNT",
]


@pytest.fixture(autouse=True)
def no_celery_app_of_the_process(monkeypatch):
    state = sys.modules.get("celery._state")
    if state is not None:
        monkeypatch.setattr(state, "_get_active_apps", tuple)
    yield
    macro = sys.modules.get("hirefire_resource.macro.celery")
    followed = getattr(macro, "_followed_apps", None)
    if followed is not None:
        followed.clear()


@pytest.fixture(autouse=True)
def no_tls_context_of_another_test(monkeypatch):
    from hirefire_resource.client import Client

    monkeypatch.setattr(Client, "_tls", None, raising=False)


@pytest.fixture(autouse=True)
def reset_hirefire(monkeypatch):
    from hirefire_resource import HireFire

    for key in _HIREFIRE_ENV:
        monkeypatch.delenv(key, raising=False)
    HireFire.reset()
    yield

    if HireFire._configuration is not None:
        HireFire._configuration.stop_dispatcher(flush=False)
    HireFire.reset()
    _wait_for_loops_to_end()


def _wait_for_loops_to_end():
    leaked: list[str] = []
    for _ in range(400):
        leaked = [
            thread.name
            for thread in threading.enumerate()
            if thread.name.startswith("hirefire-") and thread.is_alive()
        ]
        if not leaked:
            return
        time.sleep(0.005)
    assert leaked == [], f"leaked hirefire threads: {leaked}"


@pytest.fixture(autouse=True)
def block_real_network(request, monkeypatch):
    if "macro" in request.node.path.parts:
        yield
        return

    allowed = set()
    connect = socket.socket.connect
    resolve = socket.getaddrinfo

    def blocked(*args, **kwargs):
        raise OSError("Real network access is disabled in tests.")

    def guarded(self, address):
        if address in allowed:
            return connect(self, address)
        return blocked()

    def guarded_resolve(host, *args, **kwargs):
        if host in ("127.0.0.1", "localhost"):
            return resolve(host, *args, **kwargs)
        return blocked()

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_resolve)
    yield allowed


@pytest.fixture
def allow_network(block_real_network):
    return block_real_network.add


@pytest.fixture
def fake_server(allow_network):
    from tests.fake_server import FakeServer

    server = FakeServer()
    allow_network(server.address)
    yield server
    server.stop()


@pytest.fixture
def tls_redis(tmp_path):
    from tests.tls_redis import TlsRedis

    server = TlsRedis(tmp_path)
    yield server
    server.stop()


@pytest.fixture
def load_macros(monkeypatch):
    from hirefire_resource import plan

    with monkeypatch.context() as scoped:

        def load(**macros):
            scoped.setattr(plan, "load_macro", macros.get)
            for name, macro in macros.items():
                if macro is not None and not isinstance(macro, Exception):
                    scoped.setitem(sys.modules, plan.ADAPTERS[name], macro)

        yield load


@pytest.fixture
def set_HIREFIRE_TOKEN(reset_hirefire, monkeypatch):
    from tests.helpers import HIREFIRE_TOKEN

    monkeypatch.setenv("HIREFIRE_TOKEN", HIREFIRE_TOKEN)
    return HIREFIRE_TOKEN


@pytest.fixture(autouse=True)
def capture_hirefire_logs(caplog):
    caplog.set_level(logging.INFO, logger="hirefire_resource")
