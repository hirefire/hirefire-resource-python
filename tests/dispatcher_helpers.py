import email.message
import json
import time
from contextlib import contextmanager
from unittest.mock import patch

from mocket import Mocket
from mocket.mockhttp import Entry

from hirefire_resource import HireFire
from hirefire_resource.client import Client
from hirefire_resource.client import Response as ClientResponse
from tests.helpers import threads_named

INGEST_URL = "https://data.hirefire.io/metrics/ingest"
LEASE_URL = "https://data.hirefire.io/metrics/lease"


def stub_lease(granted=False, plan=None, trace=False):
    headers = {
        "HireFire-Lease-Granted": str(granted).lower(),
        "HireFire-Sample-Frequency": "15",
    }
    body = ""
    if granted:
        if plan is None:
            plan = {
                "version": 1,
                "job_queues": [
                    {"name": "worker", "strategy": "jql"},
                    {"name": "mailer", "strategy": "jql"},
                ],
            }
        if trace:
            plan = dict(plan)
            plan["trace"] = True
        body = json.dumps(plan)
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers=headers,
        body=body,
    )


def complete_body(request):
    if "body" not in vars(request):
        expected = int(request.headers.get("content-length", 0))
        received, _closed = request._parser.trailing_data
        if expected == 0 or len(received) < expected:
            return None
    return request.body


class IngestBodies:
    def _items(self):
        return [
            json.loads(body)
            for request in list(Mocket.request_list())
            if request.path == "/metrics/ingest"
            and (body := complete_body(request)) is not None
        ]

    def __len__(self):
        return len(self._items())

    def __getitem__(self, index):
        return self._items()[index]

    def __iter__(self):
        return iter(self._items())

    def __eq__(self, other):
        return self._items() == other


def capture_ingest_bodies(status=200):
    Entry.single_register(Entry.POST, INGEST_URL, status=status)
    return IngestBodies()


def answer(status=200, headers=None):
    message = email.message.Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return ClientResponse(status=status, headers=message)


@contextmanager
def ingest(submit):
    with patch.object(
        Client,
        "submit_samples",
        autospec=True,
        side_effect=lambda _, body: submit(body),
    ):
        yield


def loop_threads(name):
    return threads_named(name)


def seconds_to(call):
    started = time.perf_counter()
    call()
    return time.perf_counter() - started


def request_paths():
    return [request.path for request in Mocket.request_list()]


def configure_web_and_workers(monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    config = HireFire.configuration
    config.dyno("worker", lambda: 42)
    config.dyno("mailer", lambda: 18)
    return config.dispatcher


def configure_web_only(monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    return HireFire.configuration.dispatcher


def configure_workers_only():
    config = HireFire.configuration
    config.dyno("worker", lambda: 42)
    config.dyno("mailer", lambda: 18)
    return config.dispatcher
