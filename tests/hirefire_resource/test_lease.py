import email.message
import json
import logging
import os
import re
import threading
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from mocket import Mocket, mocketize
from mocket.mockhttp import Entry, Response

from hirefire_resource import HireFire
from hirefire_resource.client import Client
from hirefire_resource.client import Response as ClientResponse
from hirefire_resource.configuration import Configuration
from hirefire_resource.errors import RequestError
from hirefire_resource.identity import MAX_NAME_BYTES
from hirefire_resource.lease import Lease
from hirefire_resource.plan.entry import Entry as PlanEntry
from tests.helpers import at, set_HIREFIRE_TOKEN  # noqa: F401

LEASE_URL = "https://data.hirefire.io/metrics/lease"


@pytest.fixture(autouse=True)
def with_token(set_HIREFIRE_TOKEN):
    pass


def stub_lease(granted="false", **headers):
    adding_headers = {"HireFire-Lease-Granted": granted}
    adding_headers.update(headers)
    Entry.single_register(Entry.POST, LEASE_URL, status=200, headers=adding_headers)


def worker_grant():
    headers = email.message.Message()
    headers["HireFire-Lease-Granted"] = "true"
    headers["HireFire-Sample-Frequency"] = "30"
    headers["HireFire-Lease-TTL"] = "120"
    plan = {"version": 1, "job_queues": [{"name": "worker", "strategy": "jql"}]}
    return ClientResponse(200, headers, json.dumps(plan))


def test_process_id_is_stable_uuid():
    lease = Lease(HireFire.configuration)
    assert re.match(
        r"\A[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z",
        lease.process_id,
    )
    assert lease.process_id == lease.process_id


def test_not_granted_by_default():
    assert not Lease(HireFire.configuration).granted()


@mocketize
def test_granted_after_successful_poll():
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()


@mocketize
def test_denied_after_poll():
    stub_lease(granted="false", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()


@mocketize
def test_updates_sample_frequency_from_response():
    stub_lease(granted="false", **{"HireFire-Sample-Frequency": "30"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.sample_frequency == 30


@mocketize
def test_updates_ttl_from_response():
    stub_lease(granted="false", **{"HireFire-Lease-TTL": "30"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease._ttl == 30


@mocketize
def test_not_polled_before_interval_elapsed():
    stub_lease(granted="false", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    lease.request_if_due(hold=lambda _plan: True)
    assert len(Mocket.request_list()) == 1


@mocketize
def test_silently_denied_on_unauthorized():
    Entry.single_register(Entry.POST, LEASE_URL, status=401)
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()


@mocketize
def test_revokes_granted_lease_on_unauthorized():
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(
            body="",
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "15",
            },
        ),
        Response(body="", status=401),
    )

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()

        frozen.move_to(at(1015))
        lease.request_if_due(hold=lambda _plan: True)
        assert not lease.granted()


def test_transport_failure_demotes_and_waits_a_full_ttl():
    with patch.object(
        Client, "request_lease", side_effect=RequestError("Network error")
    ) as request_lease:
        lease = Lease(HireFire.configuration)
        with pytest.raises(RequestError):
            lease.request_if_due(hold=lambda _plan: True)
        assert not lease.granted()

        lease.request_if_due(hold=lambda _plan: True)
        assert request_lease.call_count == 1


@mocketize
def test_transport_failure_revokes_granted_lease():
    stub_lease(granted="true")

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()

        with patch.object(
            Client, "request_lease", side_effect=RequestError("Network error")
        ):
            frozen.move_to(at(1015))
            with pytest.raises(RequestError):
                lease.request_if_due(hold=lambda _plan: True)
            assert not lease.granted()


@mocketize
def test_ttl_update_applies_to_the_current_window():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "30"})

    with freeze_time(at(1000)):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)

    assert lease._expires_at == 1030


@mocketize
def test_raises_on_server_error():
    Entry.single_register(Entry.POST, LEASE_URL, status=500)
    lease = Lease(HireFire.configuration)

    with pytest.raises(RequestError) as exc_info:
        lease.request_if_due(hold=lambda _plan: True)

    assert "Lease request failed" in str(exc_info.value)
    assert not lease.granted()


@mocketize
def test_sends_process_id_header():
    stub_lease(granted="false", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert Mocket.last_request().headers.get("hirefire-process-id") == lease.process_id


def lease_requests():
    return len(Mocket.request_list())


@mocketize
def test_a_process_that_dropped_a_grant_asks_again_after_the_drop_wait():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "5"})

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: False)
        assert lease_requests() == 1

        frozen.move_to(at(1059))
        lease.request_if_due(hold=lambda _plan: False)
        assert lease_requests() == 1

        frozen.move_to(at(1060))
        lease.request_if_due(hold=lambda _plan: True)
        assert lease_requests() == 2
        assert lease.granted()


@mocketize
def test_the_drop_wait_is_three_times_a_ttl_that_makes_it_longer():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "30"})

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: False)

        frozen.move_to(at(1089))
        lease.request_if_due(hold=lambda _plan: False)
        assert lease_requests() == 1

        frozen.move_to(at(1090))
        lease.request_if_due(hold=lambda _plan: False)
        assert lease_requests() == 2


@mocketize
def test_a_process_that_is_denied_the_lease_asks_again_after_its_ttl():
    stub_lease(granted="false", **{"HireFire-Lease-TTL": "5"})

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: False)

        frozen.move_to(at(1005))
        lease.request_if_due(hold=lambda _plan: False)
        assert lease_requests() == 2


def test_the_drop_wait_is_a_minute():
    assert Lease.DROP_WAIT == 60


@mocketize
def test_hold_false_drops_grant_without_sampling():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [{"name": "x", "strategy": "jql", "adapter": "nope"}],
        }
    )
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
            "HireFire-Lease-TTL": "30",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    original = lease.process_id
    epoch_before = lease._epoch
    lease.request_if_due(hold=lambda _plan: False)
    assert not lease.granted()
    assert lease.job_queues == []
    assert lease.process_id != original
    assert lease._epoch == epoch_before


@mocketize
def test_sample_frequency_decrease_pulls_next_sample_forward():
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(
            body=json.dumps({"version": 1, "job_queues": []}),
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "15",
                "HireFire-Lease-TTL": "60",
            },
        ),
        Response(
            body=json.dumps({"version": 1, "job_queues": []}),
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "1",
                "HireFire-Lease-TTL": "60",
            },
        ),
    )

    mono = [5000.0]
    with patch("time.monotonic", side_effect=lambda: mono[0]):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()
        lease.sample_if_due(lambda: None)
        far_deadline = lease._next_sample_at

        lease._expires_at = mono[0] - 1
        lease.request_if_due(hold=lambda _plan: True)

        assert lease.sample_frequency == 1
        sooner = lease._next_sample_at
        assert sooner < far_deadline
        assert sooner == mono[0] + 1


def test_demote_clears_grant_and_invalidates_inflight_epoch():
    lease = Lease(HireFire.configuration)
    lease._granted = True
    lease.job_queues = [{"name": "worker", "strategy": "jql"}]
    original = lease.process_id
    epoch = lease._epoch
    lease.demote()
    assert not lease.granted()
    assert lease.job_queues == []
    assert lease.process_id == original
    assert lease._epoch == epoch + 1


@mocketize
def test_demote_during_inflight_request_discards_late_grant():
    lease = Lease(HireFire.configuration)
    client = lease._client

    def late_grant(_process_id):
        lease.demote()
        return worker_grant()

    with patch.object(client, "request_lease", side_effect=late_grant):
        lease.request_if_due(hold=lambda _plan: True)

    assert not lease.granted()
    assert lease.job_queues == []
    assert lease.sample_frequency == 15


@mocketize
def test_demote_between_epoch_check_and_commit_cannot_resurrect_grant():
    lease = Lease(HireFire.configuration)
    client = lease._client

    inner = threading.Lock()
    acquires = {"n": 0}
    commit_acquired = threading.Event()
    demote_running = threading.Event()

    class GateLock:
        def __enter__(self):
            inner.acquire()
            acquires["n"] += 1
            if acquires["n"] == 2:
                commit_acquired.set()
                if not demote_running.wait(timeout=1):
                    raise AssertionError("demote did not start during commit")
            return self

        def __exit__(self, *args):
            inner.release()
            return False

    lease._mutex = GateLock()

    def demote_when_commit_holds():
        if not commit_acquired.wait(timeout=1):
            return
        demote_running.set()
        lease.demote()

    thread = threading.Thread(target=demote_when_commit_holds)
    thread.start()
    with patch.object(client, "request_lease", return_value=worker_grant()):
        lease.request_if_due(hold=lambda _plan: True)
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert not lease.granted()
    assert lease.job_queues == []


@mocketize
def test_regrant_rearms_next_sample_immediately():
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(
            body=json.dumps({"version": 1, "job_queues": []}),
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "60",
                "HireFire-Lease-TTL": "15",
            },
        ),
        Response(
            body="",
            status=200,
            headers={
                "HireFire-Lease-Granted": "false",
                "HireFire-Sample-Frequency": "60",
                "HireFire-Lease-TTL": "15",
            },
        ),
        Response(
            body=json.dumps({"version": 1, "job_queues": []}),
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "60",
                "HireFire-Lease-TTL": "15",
            },
        ),
    )

    mono = [1000.0]
    with patch("time.monotonic", side_effect=lambda: mono[0]):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()
        lease.sample_if_due(lambda: None)
        far = lease._next_sample_at
        assert far > mono[0] + 30

        mono[0] = 1015.0
        lease._expires_at = mono[0] - 1
        lease.request_if_due(hold=lambda _plan: True)
        assert not lease.granted()

        mono[0] = 1030.0
        lease._expires_at = mono[0] - 1
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()

        rearmed = lease._next_sample_at
        assert rearmed <= mono[0] + 1
        assert rearmed < far


@mocketize
def test_parses_hyphenated_job_queue_name():
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=json.dumps(
            {
                "version": 1,
                "job_queues": [{"name": "worker-latency", "strategy": "jql"}],
            }
        ),
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert len(lease.job_queues) == 1
    assert lease.job_queues[0]["name"] == "worker-latency"


@mocketize
def test_parses_grant_trace_true():
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=json.dumps(
            {
                "version": 1,
                "trace": True,
                "job_queues": [{"name": "worker", "strategy": "jql"}],
            }
        ),
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert lease.trace() is True


@mocketize
def test_trace_false_for_string_or_missing():
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=json.dumps(
            {
                "version": 1,
                "trace": "true",
                "job_queues": [],
            }
        ),
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert lease.trace() is False


@mocketize
def test_a_grant_body_over_the_limit_fails_the_lease_request():
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body="x" * (Client.MAX_BODY_BYTES + 1),
    )
    lease = Lease(HireFire.configuration)
    with pytest.raises(RequestError, match="Response body exceeded 131072 bytes"):
        lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()


@mocketize
def test_accepts_grant_body_of_exactly_max_body_bytes(caplog):
    caplog.set_level(logging.ERROR)
    assert Client.MAX_BODY_BYTES == 131_072
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [
                {
                    "name": "worker",
                    "strategy": "jql",
                    "adapter": None,
                    "queues": [],
                    "options": {},
                }
            ],
        }
    )
    body += " " * (Client.MAX_BODY_BYTES - len(body))
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert [entry["name"] for entry in lease.job_queues] == ["worker"]
    assert caplog.text == ""


@mocketize
def test_accepts_a_plan_of_max_job_queues_with_three_queues_each(caplog):
    caplog.set_level(logging.ERROR)
    assert Lease.MAX_JOB_QUEUES == 256
    entries = [
        {
            "name": f"background_worker_{i}",
            "strategy": "jqs",
            "adapter": "rq",
            "queues": [f"critical_{i}", f"default_{i}", f"low_priority_{i}"],
            "options": {"skip_working": True},
        }
        for i in range(Lease.MAX_JOB_QUEUES)
    ]
    body = json.dumps({"version": 1, "job_queues": entries})
    assert len(body) > 32_768
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.job_queues == entries
    assert caplog.text == ""


def plan_of(valid, invalid=0):
    entries = [{"name": f"w{i}", "strategy": "jql"} for i in range(valid)]
    entries[1:1] = [{"name": "", "strategy": "jql"}] * invalid
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={"HireFire-Lease-Granted": "true"},
        body=json.dumps({"version": 1, "job_queues": entries}),
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    return lease


@mocketize
def test_logs_to_the_logger_of_the_configuration_it_was_given(caplog):
    received = []

    class Collector:
        def error(self, message):
            received.append(message)

    other = Configuration()
    other.token = "token"
    other.logger = Collector()
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={"HireFire-Lease-Granted": "true"},
        body="{not-json",
    )

    Lease(other).request_if_due(hold=lambda _plan: True)

    assert received == ["[HireFire] Lease grant body was not valid JSON. Plan ignored."]
    assert caplog.records == []


@mocketize
def test_a_plan_problem_at_every_response_is_logged_once_a_minute_and_once_when_a_plan_reads_again(
    caplog,
):
    caplog.set_level(logging.INFO)
    grant = {"HireFire-Lease-Granted": "true", "HireFire-Lease-TTL": "5"}
    bodies = ["{not json"] * 13 + ['{"job_queues": [1]}', '{"job_queues": []}']
    Entry.register(
        Entry.POST,
        LEASE_URL,
        *[Response(status=200, headers=grant, body=body) for body in bodies],
    )

    def messages():
        return [record.getMessage() for record in caplog.records]

    with freeze_time(at(1000)) as clock:
        lease = Lease(HireFire.configuration)
        for seconds in range(0, 60, 5):
            clock.move_to(at(1000 + seconds))
            lease.request_if_due(hold=lambda _plan: True)
        assert messages() == [
            "[HireFire] Lease grant body was not valid JSON. Plan ignored."
        ]

        clock.move_to(at(1060))
        lease.request_if_due(hold=lambda _plan: True)
        assert messages()[1:] == [
            "[HireFire] Lease grant body was not valid JSON. Plan ignored. "
            "(13 failed attempts in a row)"
        ]

        clock.move_to(at(1065))
        lease.request_if_due(hold=lambda _plan: True)
        assert len(messages()) == 2

        clock.move_to(at(1070))
        lease.request_if_due(hold=lambda _plan: True)
        assert messages()[2:] == [
            "[HireFire] Lease plan recovered after 14 failed attempts."
        ]


@mocketize
def test_a_dropped_grant_is_logged_once_at_info(caplog):
    caplog.set_level(logging.INFO)
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "5"})

    with freeze_time(at(1000)) as clock:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: False)
        clock.move_to(at(1060))
        lease.request_if_due(hold=lambda _plan: False)

    assert lease_requests() == 2
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            logging.INFO,
            "[HireFire] Lease grant dropped: this process cannot sample the plan "
            "(no local job-queue samplers and no executable plan adapter).",
        )
    ]


@mocketize
def test_a_request_reports_whether_a_response_was_applied():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "5"})

    with freeze_time(at(1000)) as clock:
        lease = Lease(HireFire.configuration)
        assert lease.request_if_due(hold=lambda _plan: True) is True
        assert lease.request_if_due(hold=lambda _plan: True) is False
        clock.move_to(at(1005))
        assert lease.request_if_due(hold=lambda _plan: False) is True


@mocketize
def test_a_request_with_a_rejected_token_reports_that_nothing_was_applied():
    Entry.single_register(Entry.POST, LEASE_URL, status=401)

    assert (
        Lease(HireFire.configuration).request_if_due(hold=lambda _plan: True) is False
    )


@mocketize
def test_truncates_plan_to_max_job_queues(caplog):
    caplog.set_level(logging.ERROR)

    lease = plan_of(valid=300)

    assert [entry["name"] for entry in lease.job_queues] == [
        f"w{i}" for i in range(Lease.MAX_JOB_QUEUES)
    ]
    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Lease plan truncated to 256 job queue entries."
    ]


@mocketize
def test_a_truncated_plan_counts_only_its_invalid_entries_as_invalid(caplog):
    caplog.set_level(logging.ERROR)

    lease = plan_of(valid=257, invalid=3)

    assert len(lease.job_queues) == Lease.MAX_JOB_QUEUES
    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Lease plan truncated to 256 job queue entries "
        "(3 invalid also skipped)."
    ]


@mocketize
def test_a_plan_is_not_truncated_when_its_valid_entries_fit(caplog):
    caplog.set_level(logging.ERROR)

    lease = plan_of(valid=256, invalid=50)

    assert len(lease.job_queues) == Lease.MAX_JOB_QUEUES
    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Lease plan skipped 50 invalid job queue entries."
    ]


@mocketize
def test_a_single_invalid_plan_entry_is_named_in_the_singular(caplog):
    caplog.set_level(logging.ERROR)

    lease = plan_of(valid=2, invalid=1)

    assert [entry["name"] for entry in lease.job_queues] == ["w0", "w1"]
    assert [record.getMessage() for record in caplog.records] == [
        "[HireFire] Lease plan skipped 1 invalid job queue entry."
    ]


@mocketize
def test_skips_invalid_plan_entries(caplog):
    caplog.set_level(logging.ERROR)
    long_name = "a" * (MAX_NAME_BYTES + 1)
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [
                "not-a-hash",
                {"name": "", "strategy": "jql"},
                {"name": "ok", "strategy": ""},
                {"name": long_name, "strategy": "jql"},
                {
                    "name": "worker",
                    "strategy": "jql",
                    "adapter": None,
                    "queues": [],
                    "options": {},
                },
            ],
        }
    )
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert len(lease.job_queues) == 1
    assert lease.job_queues[0]["name"] == "worker"
    assert "skipped" in caplog.text


@mocketize
def test_invalid_json_grant_body_is_ignored(caplog):
    caplog.set_level(logging.ERROR)
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body="{not-json",
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert lease.job_queues == []
    assert "not valid JSON" in caplog.text


@mocketize
def test_a_grant_body_nested_too_deep_to_parse_replaces_the_plan_with_an_empty_one(
    caplog,
):
    caplog.set_level(logging.ERROR)
    grant = {"HireFire-Lease-Granted": "true", "HireFire-Lease-TTL": "5"}
    plan = json.dumps({"job_queues": [{"name": "worker", "strategy": "jql"}]})
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(status=200, headers=grant, body=plan),
        Response(status=200, headers=grant, body="[" * 60_000 + "]" * 60_000),
    )

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert [entry["name"] for entry in lease.job_queues] == ["worker"]

        frozen.move_to(at(1005))
        lease.request_if_due(hold=lambda _plan: True)

    assert lease.granted()
    assert lease.job_queues == []
    assert [record.getMessage()[-13:] for record in caplog.records] == ["Plan ignored."]


@mocketize
def test_sample_if_due_yields_when_granted_and_due():
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)

    sampled = []
    lease.sample_if_due(lambda: sampled.append(True))
    assert sampled == [True]


@mocketize
def test_sample_if_due_skips_when_not_granted():
    stub_lease(granted="false", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)

    sampled = []
    lease.sample_if_due(lambda: sampled.append(True))
    assert sampled == []


@mocketize
def test_sample_if_due_skips_when_not_yet_due():
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    lease.sample_if_due(lambda: None)

    sampled = []
    lease.sample_if_due(lambda: sampled.append(True))
    assert sampled == []


@mocketize
def test_failed_sample_consumes_its_window():
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)

    def boom():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        lease.sample_if_due(boom)

    sampled = []
    lease.sample_if_due(lambda: sampled.append(True))
    assert sampled == []


@mocketize
def test_sample_if_due_advances_next_sample_at():
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": "10"})

    with freeze_time(at(1000)):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        lease.sample_if_due(lambda: None)
        assert lease._next_sample_at == 1010


@mocketize
def test_retains_sample_frequency_when_the_header_is_absent():
    stub_lease(granted="true")
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert lease.sample_frequency == 15


@mocketize
def test_grants_only_on_a_literal_true():
    stub_lease(granted="1", **{"HireFire-Sample-Frequency": "15"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()


@pytest.mark.parametrize("value", ["0", "-5", "abc", "10.5", "15abc", "", " "])
@mocketize
def test_ignores_a_sample_frequency_that_is_not_a_positive_whole_number(value):
    stub_lease(granted="true", **{"HireFire-Sample-Frequency": value})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.sample_frequency == 15


@mocketize
def test_clamps_an_over_large_sample_frequency_to_the_ceiling():
    stub_lease(
        granted="true",
        **{"HireFire-Sample-Frequency": "99999"},
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.sample_frequency == Lease.SAMPLE_FREQUENCY_BOUNDS[1]


@pytest.mark.parametrize("value", ["0", "-5", "abc", "10.5", "15abc", "", " "])
@mocketize
def test_ignores_a_ttl_that_is_not_a_positive_whole_number(value):
    stub_lease(granted="true", **{"HireFire-Lease-TTL": value})

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        frozen.move_to(at(1014))
        lease.request_if_due(hold=lambda _plan: True)
        assert lease_requests() == 1
        frozen.move_to(at(1015))
        lease.request_if_due(hold=lambda _plan: True)
        assert lease_requests() == 2


@mocketize
def test_ignores_a_ttl_with_more_digits_than_an_integer_may_have():
    import sys

    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("int conversion is unlimited")
    stub_lease(
        granted="true",
        **{"HireFire-Lease-TTL": "1" * (limit + 10)},
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease._ttl == 15


@mocketize
def test_clamps_a_small_ttl_to_the_floor():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "1"})
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease._ttl == Lease.TTL_BOUNDS[0]


@mocketize
def test_clamps_an_over_large_ttl_to_the_ceiling():
    stub_lease(
        granted="true",
        **{"HireFire-Lease-TTL": "99999"},
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease._ttl == Lease.TTL_BOUNDS[1]


@mocketize
def test_closes_the_underlying_client():
    stub_lease(granted="true")
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    lease.close()
    assert lease._client._connection is None


@mocketize
def test_unauthorized_ignores_frequency_and_ttl_headers():
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=401,
        headers={"HireFire-Sample-Frequency": "99", "HireFire-Lease-TTL": "99"},
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()
    assert lease.sample_frequency == 15


@mocketize
def test_expiry_paces_off_the_monotonic_clock_not_the_wall_clock():
    stub_lease(granted="true", **{"HireFire-Lease-TTL": "30"})

    mono = [5000.0]
    with freeze_time(at(1000)), patch("time.monotonic", side_effect=lambda: mono[0]):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)

    assert lease._expires_at == 5030.0


@mocketize
def test_forked_child_reissues_identity_and_re_requests_the_lease():
    stub_lease(granted="true")
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    original_process_id = lease.process_id
    lease._expires_at = 0

    polled_ids: list[str] = []
    real_request = lease._client.request_lease

    def capture(process_id: str):
        polled_ids.append(process_id)
        return real_request(process_id)

    child_pid = os.getpid() + 1
    with patch.object(lease._client, "request_lease", side_effect=capture):
        with patch("os.getpid", return_value=child_pid):
            lease.request_if_due(hold=lambda _plan: True)

    assert lease.process_id != original_process_id
    assert polled_ids == [lease.process_id]
    assert lease._owner_pid == child_pid


@mocketize
def test_unauthorized_clears_prior_job_queues():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [{"name": "worker", "strategy": "jql"}],
        }
    )
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(
            body=body,
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "15",
            },
        ),
        Response(body="", status=401),
    )

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()
        assert lease.job_queues

        frozen.move_to(at(1015))
        lease.request_if_due(hold=lambda _plan: True)
        assert not lease.granted()
        assert lease.job_queues == []


@mocketize
def test_deny_after_grant_clears_job_queues_plan():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [
                {
                    "name": "worker",
                    "strategy": "jql",
                    "adapter": "celery",
                    "queues": [],
                    "options": {},
                }
            ],
        }
    )
    Entry.register(
        Entry.POST,
        LEASE_URL,
        Response(
            body=body,
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "15",
            },
        ),
        Response(
            body="",
            status=200,
            headers={
                "HireFire-Lease-Granted": "false",
                "HireFire-Sample-Frequency": "15",
            },
        ),
    )

    with freeze_time(at(1000)) as frozen:
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()
        assert lease.job_queues

        frozen.move_to(at(1015))
        lease.request_if_due(hold=lambda _plan: True)
        assert not lease.granted()
        assert lease.job_queues == []


@mocketize
def test_transport_failure_clears_prior_job_queues():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [{"name": "worker", "strategy": "jql"}],
        }
    )
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.job_queues

    lease._expires_at = 0
    with patch.object(lease._client, "request_lease", side_effect=RequestError("boom")):
        with pytest.raises(RequestError):
            lease.request_if_due(hold=lambda _plan: True)
    assert not lease.granted()
    assert lease.job_queues == []


@mocketize
def test_non_object_or_non_array_plan_body_yields_empty_job_queues():
    for body in [
        json.dumps([]),
        json.dumps("string"),
        json.dumps({"version": 1, "job_queues": {}}),
    ]:
        Entry.single_register(
            Entry.POST,
            LEASE_URL,
            status=200,
            headers={
                "HireFire-Lease-Granted": "true",
                "HireFire-Sample-Frequency": "15",
            },
            body=body,
        )
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted(), body
        assert lease.job_queues == [], body


@mocketize
def test_hold_receives_parsed_job_queues():
    entry = {
        "name": "worker",
        "strategy": "jql",
        "adapter": "celery",
        "queues": ["default"],
        "options": {},
    }
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=json.dumps({"version": 1, "job_queues": [entry]}),
    )
    received = []

    def hold(queues):
        received.extend(queues)
        return True

    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=hold)
    assert len(received) == 1
    assert received[0]["name"] == "worker"
    assert received[0]["adapter"] == "celery"
    assert lease.trace() is False


@mocketize
def test_parses_grant_job_queues_body():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [
                {
                    "name": "  worker  ",
                    "strategy": " jql ",
                    "adapter": "celery",
                    "queues": ["default"],
                },
                {"name": "", "strategy": "jql"},
                {"name": "mailer", "strategy": "jqs"},
            ],
        }
    )
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert len(lease.job_queues) == 2
    assert lease.job_queues[0]["name"] == "worker"
    assert lease.job_queues[0]["strategy"] == "jql"
    assert lease.job_queues[0]["adapter"] == "celery"
    assert lease.job_queues[1]["name"] == "mailer"


@mocketize
def test_json_null_adapter_is_strategy_only():
    body = json.dumps(
        {
            "version": 1,
            "job_queues": [
                {
                    "name": "worker",
                    "strategy": "jql",
                    "adapter": None,
                    "queues": ["default"],
                },
                {"name": None, "strategy": "jql", "adapter": "celery"},
                {"name": "mailer", "strategy": None},
            ],
        }
    )
    Entry.single_register(
        Entry.POST,
        LEASE_URL,
        status=200,
        headers={
            "HireFire-Lease-Granted": "true",
            "HireFire-Sample-Frequency": "15",
        },
        body=body,
    )
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    assert lease.granted()
    assert len(lease.job_queues) == 1
    entry = lease.job_queues[0]
    assert entry["name"] == "worker"
    assert entry["strategy"] == "jql"
    assert entry.get("adapter") == ""
    assert PlanEntry(entry).local()


def test_parse_grant_body_preserves_trace_for_non_array_job_queues():
    grant = Lease(HireFire.configuration)._parse_grant_body(
        json.dumps({"version": 1, "trace": True, "job_queues": {}})
    )

    assert grant.trace is True
    assert grant.job_queues == []


@mocketize
def test_a_forked_child_does_not_sample_under_the_grant_it_inherited():
    stub_lease(granted="true")
    lease = Lease(HireFire.configuration)
    lease.request_if_due(hold=lambda _plan: True)
    inherited = lease.process_id

    sampled = []
    with patch("os.getpid", return_value=os.getpid() + 1):
        lease.sample_if_due(lambda: sampled.append(True))

    assert sampled == []
    assert not lease.granted()
    assert lease.process_id != inherited


def newer_request_wins(lease, outcome):
    calls = []

    def request_lease(_process_id):
        calls.append(True)
        if len(calls) > 1:
            return worker_grant()
        lease.demote()
        assert lease.request_if_due(hold=lambda _plan: True)
        return outcome()

    return patch.object(Client, "request_lease", side_effect=request_lease)


def test_a_request_that_fails_after_a_newer_one_was_granted_leaves_that_grant_in_place():
    lease = Lease(HireFire.configuration)

    def fail():
        raise RequestError("Network error")

    with newer_request_wins(lease, fail):
        assert lease.request_if_due(hold=lambda _plan: True) is False

    assert lease.granted()
    assert [entry["name"] for entry in lease.job_queues] == ["worker"]


def test_a_server_error_that_arrives_after_a_newer_grant_leaves_that_grant_in_place():
    lease = Lease(HireFire.configuration)

    with newer_request_wins(
        lease, lambda: ClientResponse(500, email.message.Message())
    ):
        with pytest.raises(RequestError, match="500 status"):
            lease.request_if_due(hold=lambda _plan: True)

    assert lease.granted()
    assert [entry["name"] for entry in lease.job_queues] == ["worker"]


def lease_response(granted="true", status=200, body="", **headers):
    message = email.message.Message()
    message["HireFire-Lease-Granted"] = granted
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return ClientResponse(status, message, body)


def answers(*responses):
    return patch.object(Client, "request_lease", side_effect=list(responses))


def due_again(lease):
    lease._expires_at = 0


def test_a_new_lease_is_not_granted_traces_nothing_and_has_no_plan():
    lease = Lease(HireFire.configuration)

    assert lease.granted() is False
    assert lease.trace() is False
    assert lease.job_queues == []


def test_a_grant_that_arrives_after_a_newer_request_reports_that_nothing_was_applied():
    lease = Lease(HireFire.configuration)

    with newer_request_wins(lease, worker_grant):
        assert lease.request_if_due(hold=lambda _plan: True) is False


def test_a_demoted_lease_is_requested_again_at_once():
    lease = Lease(HireFire.configuration)

    with answers(
        lease_response(HireFire_Lease_TTL="60"),
        lease_response(HireFire_Lease_TTL="60"),
    ) as request:
        lease.request_if_due(hold=lambda _plan: True)
        lease.request_if_due(hold=lambda _plan: True)
        assert request.call_count == 1

        lease.demote()
        lease.request_if_due(hold=lambda _plan: True)
        assert request.call_count == 2


def test_a_renewed_grant_keeps_the_time_of_its_next_sample():
    mono = [1000.0]
    grant = {"HireFire_Sample_Frequency": "60", "HireFire_Lease_TTL": "15"}
    with (
        patch("time.monotonic", side_effect=lambda: mono[0]),
        answers(lease_response(**grant), lease_response(**grant)),
    ):
        lease = Lease(HireFire.configuration)
        lease.request_if_due(hold=lambda _plan: True)
        lease.sample_if_due(lambda: None)
        assert lease._next_sample_at == 1060.0

        mono[0] = 1015.0
        lease.request_if_due(hold=lambda _plan: True)

        assert lease.granted()
        assert lease._next_sample_at == 1060.0


def test_a_grant_is_given_up_when_its_plan_changes_to_one_the_process_cannot_sample():
    lease = Lease(HireFire.configuration)
    plan = json.dumps({"job_queues": [{"name": "worker", "strategy": "jql"}]})

    with answers(lease_response(body=plan), lease_response(body=plan)):
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.granted()

        due_again(lease)
        lease.request_if_due(hold=lambda _plan: False)

    assert not lease.granted()
    assert lease.job_queues == []


def test_a_lease_that_loses_its_grant_to_a_rejected_token_stops_tracing():
    lease = Lease(HireFire.configuration)
    plan = json.dumps({"trace": True, "job_queues": []})

    with answers(lease_response(body=plan), lease_response(status=401)):
        lease.request_if_due(hold=lambda _plan: True)
        assert lease.trace() is True

        due_again(lease)
        lease.request_if_due(hold=lambda _plan: True)

    assert lease.trace() is False


def test_a_denied_lease_traces_nothing():
    lease = Lease(HireFire.configuration)

    with answers(lease_response(granted="false")):
        lease.request_if_due(hold=lambda _plan: True)

    assert lease.trace() is False


def test_a_grant_whose_body_cannot_be_read_traces_nothing():
    lease = Lease(HireFire.configuration)

    with answers(lease_response(body="not json")):
        lease.request_if_due(hold=lambda _plan: True)

    assert lease.granted()
    assert lease.trace() is False


def test_a_plan_entry_with_a_name_of_exactly_the_byte_limit_is_kept():
    lease = Lease(HireFire.configuration)
    name = "w" * MAX_NAME_BYTES
    plan = json.dumps({"job_queues": [{"name": name, "strategy": "jql"}]})

    with answers(lease_response(body=plan)):
        lease.request_if_due(hold=lambda _plan: True)

    assert [entry["name"] for entry in lease.job_queues] == [name]
