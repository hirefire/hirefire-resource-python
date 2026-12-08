from __future__ import annotations

import os
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from hirefire_resource.source.cpu.usage import Usage


def reading(mapping):
    return lambda path: mapping.get(path)


def test_reading_labels_the_active_source():
    with patch.object(
        Usage,
        "read",
        side_effect=reading({Usage.CGROUP_V2_USAGE: "usage_usec 2500000"}),
    ):
        seconds, source = Usage.reading()
        assert abs(seconds - 2.5) < 0.0001
        assert source == "cgroup_v2"


def test_reading_labels_the_source_it_falls_through_to():
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V1_USAGE: "3000000000"})
    ):
        seconds, source = Usage.reading()
        assert abs(seconds - 3.0) < 0.0001
        assert source == "cgroup_v1"


def test_reading_returns_none_when_every_source_fails():
    with (
        patch.object(Usage, "cgroup_v2_seconds", return_value=None),
        patch.object(Usage, "cgroup_v1_seconds", return_value=None),
        patch.object(Usage, "proc_namespace_seconds", return_value=None),
        patch.object(Usage, "process_seconds", return_value=None),
    ):
        assert Usage.reading() == (None, None)


def test_reading_falls_back_to_proc_namespace_sum():
    mapping = {
        "/proc/1/stat": "1 (ruby) S 0 1 1 0 -1 0 0 0 0 0 500 250 0 0 20 0 1 0 9 0 0",
        "/proc/2/stat": "2 (puma (worker)) S 1 1 1 0 -1 0 0 0 0 0 150 100 0 0 20 0 1 0 9 0 0",
    }
    with (
        patch.object(Usage, "read", side_effect=reading(mapping)),
        patch(
            "hirefire_resource.source.cpu.usage.glob.glob", return_value=list(mapping)
        ),
        patch.object(Usage, "clock_ticks", return_value=100),
    ):
        seconds, source = Usage.reading()
        assert abs(seconds - 10.0) < 0.0001
        assert source == "proc"


def test_a_process_name_cut_inside_a_character_is_read_and_its_time_counted(
    tmp_path, monkeypatch
):
    stats = {
        "1": b"1 (python) S 0 1 1 0 -1 0 0 0 0 0 500 250 0 0 20 0 1 0 9 0 0\n",
        "2": b"2 (traitement-caf\xc3) S 1 1 1 0 -1 0 0 0 0 0 150 100 0 0 20 0 1 0 9 0 0\n",
    }
    for pid, line in stats.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "stat").write_bytes(line)
    monkeypatch.setattr(Usage, "CGROUP_V2_USAGE", str(tmp_path / "cpu.stat"))
    monkeypatch.setattr(Usage, "CGROUP_V1_USAGE", str(tmp_path / "cpuacct.usage"))
    monkeypatch.setattr(Usage, "PROC_STAT_GLOB", str(tmp_path / "[0-9]*" / "stat"))

    with patch.object(Usage, "clock_ticks", return_value=100):
        assert Usage.reading() == (10.0, "proc")


def test_proc_namespace_seconds_none_without_proc():
    with patch("hirefire_resource.source.cpu.usage.glob.glob", return_value=[]):
        assert Usage.proc_namespace_seconds() is None


def test_stat_ticks_parses_around_comm_with_spaces_and_parens():
    line = "4242 (rails (worker)) S 1 1 1 0 -1 0 0 0 0 0 500 250 0 0 20 0 1 0 100 0 0"
    assert Usage.stat_ticks(line) == 750


def test_reading_falls_back_to_process_clock():
    with (
        patch.object(Usage, "read", return_value=None),
        patch("hirefire_resource.source.cpu.usage.glob.glob", return_value=[]),
    ):
        seconds, source = Usage.reading()
        assert isinstance(seconds, float)
        assert source == "process"


@pytest.fixture
def three_processors(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 3)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2}, raising=False)


def test_available_cpus_reads_cgroup_v2_quota():
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "50000 100000"})
    ):
        assert abs(Usage.available_cpus() - 0.5) < 0.0001


@pytest.mark.parametrize("content", ["max 100000", "max"])
def test_available_cpus_ignores_unlimited_v2_quota(content, three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: content})
    ):
        assert Usage.available_cpus() == 3


def test_available_cpus_ignores_a_non_positive_v2_quota(three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "0 100000"})
    ):
        assert Usage.available_cpus() == 3


def test_available_cpus_reads_cgroup_v1_quota():
    mapping = {Usage.CGROUP_V1_QUOTA: "150000", Usage.CGROUP_V1_PERIOD: "100000"}
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        assert abs(Usage.available_cpus() - 1.5) < 0.0001


def test_available_cpus_falls_back_to_processor_count():
    with patch.object(Usage, "read", return_value=None):
        assert Usage.available_cpus() == Usage.processor_count()


def test_the_processor_count_is_the_number_of_cpus_the_process_may_run_on(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 14)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1}, raising=False)

    assert Usage.processor_count() == 2


def test_the_processor_count_is_the_cpu_count_of_the_machine_without_an_affinity_call(
    monkeypatch,
):
    monkeypatch.setattr(os, "cpu_count", lambda: 14)
    monkeypatch.delattr(os, "sched_getaffinity", raising=False)

    assert Usage.processor_count() == 14


def test_cedar_shared_1x_entitlement_from_memory_fingerprint(monkeypatch):
    monkeypatch.setenv("DYNO", "worker.1")
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "536870912"})
    ):
        assert Usage.available_cpus() == 1.0


def test_cedar_shared_2x_entitlement_from_memory_fingerprint(monkeypatch):
    monkeypatch.setenv("DYNO", "worker.1")
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "1073741824"})
    ):
        assert Usage.available_cpus() == 2.0


def test_cedar_dedicated_fingerprint_falls_through_to_processor_count(
    monkeypatch, three_processors
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "2684354560"})
    ):
        assert Usage.available_cpus() == 3


def test_entitlement_ignored_off_heroku(three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "536870912"})
    ):
        assert Usage.available_cpus() == 3


def test_heroku_entitlement_without_a_readable_memory_limit_falls_through(
    monkeypatch, three_processors
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Usage, "read", return_value=None):
        assert Usage.available_cpus() == 3


def test_cgroup_quota_wins_over_entitlement(monkeypatch):
    monkeypatch.setenv("DYNO", "web-5fb9c979-lft2l")
    mapping = {
        Usage.CGROUP_V2_QUOTA: "90000 100000",
        Usage.CEDAR_MEMORY_LIMIT: "536870912",
    }
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        assert abs(Usage.available_cpus() - 0.9) < 0.0001


def test_render_entitlement_from_render_cpu_count(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.5")
    with patch.object(Usage, "read", side_effect=reading({})):
        assert abs(Usage.available_cpus() - 0.5) < 0.0001


def test_render_entitlement_ignored_off_render(monkeypatch, three_processors):
    monkeypatch.setenv("RENDER_CPU_COUNT", "8")
    with patch.object(Usage, "read", side_effect=reading({})):
        assert Usage.available_cpus() == 3


def test_render_without_a_cpu_count_falls_through_to_processor_count(
    monkeypatch, three_processors
):
    monkeypatch.setenv("RENDER", "true")
    with patch.object(Usage, "read", side_effect=reading({})):
        assert Usage.available_cpus() == 3


def test_render_cpu_count_zero_or_non_numeric_falls_through(
    monkeypatch, three_processors
):
    monkeypatch.setenv("RENDER", "true")
    with patch.object(Usage, "read", side_effect=reading({})):
        monkeypatch.setenv("RENDER_CPU_COUNT", "0")
        assert Usage.available_cpus() == 3
        monkeypatch.setenv("RENDER_CPU_COUNT", "nope")
        assert Usage.available_cpus() == 3


@pytest.mark.parametrize("blank", [" ", "\t", " \n", ""])
def test_a_blank_dyno_variable_does_not_make_a_heroku_dyno(
    monkeypatch, three_processors, blank
):
    monkeypatch.setenv("DYNO", blank)
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "536870912"})
    ):
        assert Usage.available_cpus() == 3


def test_a_dyno_variable_with_white_space_around_it_makes_a_heroku_dyno(
    monkeypatch, three_processors
):
    monkeypatch.setenv("DYNO", " worker.1\n")
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CEDAR_MEMORY_LIMIT: "536870912"})
    ):
        assert Usage.available_cpus() == 1.0


@pytest.mark.parametrize("blank", [" ", "\t", " \n", ""])
def test_a_blank_render_variable_does_not_make_a_render_service(
    monkeypatch, three_processors, blank
):
    monkeypatch.setenv("RENDER", blank)
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.5")
    with patch.object(Usage, "read", side_effect=reading({})):
        assert Usage.available_cpus() == 3


def test_a_render_variable_with_white_space_around_it_makes_a_render_service(
    monkeypatch, three_processors
):
    monkeypatch.setenv("RENDER", " true\n")
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.5")
    with patch.object(Usage, "read", side_effect=reading({})):
        assert Usage.available_cpus() == 0.5


def test_cgroup_quota_wins_over_render_entitlement(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "8")
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "50000 100000"})
    ):
        assert abs(Usage.available_cpus() - 0.5) < 0.0001


def test_read_returns_stripped_file_contents(tmp_path):
    file = tmp_path / "usage"
    file.write_text(" 42\n")
    assert Usage.read(str(file)) == "42"


def test_read_returns_none_for_missing_path():
    assert Usage.read("/nonexistent/cgroup/file") is None


def test_read_returns_none_when_the_file_disappears_between_check_and_read():
    with (
        patch("os.access", return_value=True),
        patch("builtins.open", side_effect=OSError),
    ):
        assert Usage.read("/proc/1/stat") is None


def test_clock_ticks_reads_sysconf():
    ticks = Usage.clock_ticks()
    assert isinstance(ticks, int)
    assert ticks > 0


def test_clock_ticks_falls_back_to_100():
    with patch("os.sysconf", side_effect=ValueError):
        assert Usage.clock_ticks() == 100


def test_positive_clock_ticks_rejects_zero_and_negative():
    with patch.object(Usage, "clock_ticks", return_value=0):
        assert Usage.positive_clock_ticks() == 100
    with patch.object(Usage, "clock_ticks", return_value=-1):
        assert Usage.positive_clock_ticks() == 100
    with patch.object(Usage, "clock_ticks", return_value=250):
        assert Usage.positive_clock_ticks() == 250


def test_cgroup_v2_without_a_usage_usec_line_falls_through_to_v1():
    mapping = {
        Usage.CGROUP_V2_USAGE: "user_usec 1000000\nsystem_usec 500000",
        Usage.CGROUP_V1_USAGE: "3000000000",
    }
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        seconds, source = Usage.reading()
        assert abs(seconds - 3.0) < 0.0001
        assert source == "cgroup_v1"


def test_available_cpus_ignores_v1_unlimited_quota(three_processors):
    mapping = {Usage.CGROUP_V1_QUOTA: "-1", Usage.CGROUP_V1_PERIOD: "100000"}
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        assert Usage.available_cpus() == 3


def test_available_cpus_ignores_a_non_positive_v1_quota(three_processors):
    mapping = {Usage.CGROUP_V1_QUOTA: "0", Usage.CGROUP_V1_PERIOD: "100000"}
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        assert Usage.available_cpus() == 3


def test_stat_ticks_counts_the_time_of_children_the_process_waited_for():
    line = "7 (rq worker) S 1 1 1 0 -1 0 0 0 0 0 500 250 4000 300 20 0 1 0 100 0 0"
    assert Usage.stat_ticks(line) == 5050


def test_stat_ticks_returns_none_for_a_line_that_ends_before_the_child_times():
    assert Usage.stat_ticks("7 (ruby) S 1 1 1 0 -1 0 0 0 0 0 500 250 4000") is None


def test_stat_ticks_returns_none_for_a_child_time_that_is_not_a_number():
    line = "7 (ruby) S 1 1 1 0 -1 0 0 0 0 0 500 250 cutime 0 20 0 1 0 100 0 0"
    assert Usage.stat_ticks(line) is None


def test_stat_ticks_returns_none_for_a_line_without_a_comm_paren():
    assert Usage.stat_ticks("123 ruby S 0 1 1 0") is None


def test_stat_ticks_returns_none_for_a_truncated_line():
    assert Usage.stat_ticks("123 (ruby) S 0 1") is None


def test_stat_ticks_returns_none_for_non_numeric_fields():
    line = "123 (ruby) S 0 1 1 0 -1 0 0 0 0 0 utime stime 0 0 20 0 1 0 9 0 0"
    assert Usage.stat_ticks(line) is None


def test_proc_namespace_seconds_none_when_every_entry_is_unreadable():
    with (
        patch(
            "hirefire_resource.source.cpu.usage.glob.glob",
            return_value=["/proc/1/stat", "/proc/2/stat"],
        ),
        patch.object(Usage, "read", return_value=None),
    ):
        assert Usage.proc_namespace_seconds() is None


def test_a_garbled_proc_stat_entry_is_skipped_and_the_rest_counted():
    mapping = {
        "/proc/1/stat": "1 (ruby) S 0 1 1 0 -1 0 0 0 0 0 500 250 0 0 20 0 1 0 9 0 0",
        "/proc/2/stat": "2 garbled stat line",
    }
    with (
        patch.object(Usage, "read", side_effect=reading(mapping)),
        patch(
            "hirefire_resource.source.cpu.usage.glob.glob", return_value=list(mapping)
        ),
        patch.object(Usage, "clock_ticks", return_value=100),
    ):
        assert abs(Usage.proc_namespace_seconds() - 7.5) < 0.0001


def test_reading_falls_through_on_malformed_cgroup_v2():
    mapping = {
        Usage.CGROUP_V2_USAGE: "usage_usec notanumber",
        Usage.CGROUP_V1_USAGE: "3000000000",
    }
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        seconds, source = Usage.reading()
        assert abs(seconds - 3.0) < 0.0001
        assert source == "cgroup_v1"


def test_cgroup_v2_zero_usage_is_accepted_not_fallthrough():
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_USAGE: "usage_usec 0"})
    ):
        seconds, source = Usage.reading()
        assert abs(seconds - 0.0) < 0.0001
        assert source == "cgroup_v2"


def test_cgroup_v1_zero_usage_is_accepted_not_fallthrough():
    with patch.object(Usage, "read", side_effect=reading({Usage.CGROUP_V1_USAGE: "0"})):
        seconds, source = Usage.reading()
        assert abs(seconds - 0.0) < 0.0001
        assert source == "cgroup_v1"


def test_cgroup_v2_nan_usage_falls_through():
    mapping = {
        Usage.CGROUP_V2_USAGE: "usage_usec NaN",
        Usage.CGROUP_V1_USAGE: "3000000000",
    }
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        seconds, source = Usage.reading()
        assert abs(seconds - 3.0) < 0.0001
        assert source == "cgroup_v1"


def test_cgroup_v2_infinity_usage_falls_through():
    mapping = {
        Usage.CGROUP_V2_USAGE: "usage_usec Infinity",
        Usage.CGROUP_V1_USAGE: "3000000000",
    }
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        seconds, source = Usage.reading()
        assert abs(seconds - 3.0) < 0.0001
        assert source == "cgroup_v1"


def test_available_cpus_ignores_nan_v2_quota(three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "NaN 100000"})
    ):
        assert Usage.available_cpus() == 3


def test_available_cpus_ignores_infinity_v2_quota(three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "Infinity 100000"})
    ):
        assert Usage.available_cpus() == 3


def test_available_cpus_falls_through_on_malformed_quota(three_processors):
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "garbage 100000"})
    ):
        assert Usage.available_cpus() == 3


def test_available_cpus_is_none_when_every_source_fails():
    with (
        patch.object(Usage, "cgroup_v2_quota", return_value=None),
        patch.object(Usage, "cgroup_v1_quota", return_value=None),
        patch.object(Usage, "heroku_entitlement", return_value=None),
        patch.object(Usage, "render_entitlement", return_value=None),
        patch.object(Usage, "processor_count", return_value=None),
    ):
        assert Usage.available_cpus() is None


def test_cgroup_usage_is_read_in_seconds():
    with patch.object(
        Usage,
        "read",
        side_effect=reading(
            {
                Usage.CGROUP_V2_USAGE: "usage_usec 2500000\nuser_usec 1",
                Usage.CGROUP_V1_USAGE: "3000000000",
            }
        ),
    ):
        assert Usage.cgroup_v2_seconds() == 2.5
        assert Usage.cgroup_v1_seconds() == 3.0


def test_a_cgroup_v2_usage_line_without_a_value_reads_as_missing():
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_USAGE: "usage_usec"})
    ):
        assert Usage.cgroup_v2_seconds() is None


def test_a_proc_stat_entry_that_cannot_be_read_or_parsed_is_skipped_wherever_it_is():
    mapping = {
        "/proc/1/stat": None,
        "/proc/2/stat": "2 garbled stat line",
        "/proc/3/stat": "3 (ruby) S 0 1 1 0 -1 0 0 0 0 0 500 250 0 0 20 0 1 0 9 0 0",
    }
    with (
        patch.object(Usage, "read", side_effect=reading(mapping)),
        patch(
            "hirefire_resource.source.cpu.usage.glob.glob", return_value=list(mapping)
        ),
        patch.object(Usage, "clock_ticks", return_value=100),
    ):
        assert Usage.proc_namespace_seconds() == 7.5


def test_stat_ticks_returns_none_for_a_long_line_without_a_comm_paren():
    line = "7 ruby S 1 1 1 0 -1 0 0 0 0 0 500 250 4000 300 20 0 1 0 100 0 0"

    assert Usage.stat_ticks(line) is None


def test_a_clock_of_one_tick_per_second_is_used():
    with patch.object(Usage, "clock_ticks", return_value=1):
        assert Usage.positive_clock_ticks() == 1


def test_an_empty_or_a_one_field_cgroup_v2_quota_reads_as_missing():
    for content in ("", "100000"):
        with patch.object(
            Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: content})
        ):
            assert Usage.cgroup_v2_quota() is None


def test_the_smallest_cgroup_v2_quota_and_period_are_used():
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "1 100000"})
    ):
        assert Usage.cgroup_v2_quota() == 0.00001
    with patch.object(
        Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: "100000 1"})
    ):
        assert Usage.cgroup_v2_quota() == 100000.0


def test_a_cgroup_v2_quota_or_period_of_zero_reads_as_missing():
    for content in ("0 100000", "100000 0"):
        with patch.object(
            Usage, "read", side_effect=reading({Usage.CGROUP_V2_QUOTA: content})
        ):
            assert Usage.cgroup_v2_quota() is None


def v1_quota(quota, period):
    mapping = {Usage.CGROUP_V1_QUOTA: quota, Usage.CGROUP_V1_PERIOD: period}
    with patch.object(Usage, "read", side_effect=reading(mapping)):
        return Usage.cgroup_v1_quota()


def test_the_smallest_cgroup_v1_quota_and_period_are_used():
    assert v1_quota("1", "100000") == 0.00001
    assert v1_quota("100000", "1") == 100000.0


def test_a_cgroup_v1_quota_or_period_that_is_zero_or_missing_reads_as_missing():
    assert v1_quota("0", "100000") is None
    assert v1_quota("100000", "0") is None
    assert v1_quota(None, "100000") is None
    assert v1_quota("100000", None) is None


def test_the_processor_count_asks_for_the_affinity_of_this_process(monkeypatch):
    asked = []
    monkeypatch.setattr(
        os, "sched_getaffinity", lambda pid: asked.append(pid) or {0}, raising=False
    )

    assert Usage.processor_count() == 1
    assert asked == [0]


FIXTURE_ROOT = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), os.pardir, os.pardir, os.pardir, "fixtures", "cpu"
    )
)

NPROC_SENTINEL = 97

CEDAR_DEDICATED = (
    "performance_m",
    "performance_l",
    "performance_l_ram",
    "performance_xl",
    "performance_2xl",
)

FIR_CPU_MAX = (
    ("dyno_1c_0_5gb_cpu_max.txt", 0.9),
    ("cpu_max_2c.txt", 1.8),
    ("cpu_max_4c.txt", 3.6),
    ("cpu_max_8c.txt", 7.2),
    ("cpu_max_16c.txt", 14.4),
    ("cpu_max_32c.txt", 28.8),
)

RENDER_PLAN_MATRIX = (
    ("free_cpu_max.txt", 0.15),
    ("starter_cpu_max.txt", 0.5),
    ("standard_cpu_max.txt", 1.0),
    ("pro_cpu_max.txt", 2.0),
    ("pro_plus_cpu_max.txt", 4.0),
    ("pro_max_cpu_max.txt", 4.0),
    ("pro_ultra_cpu_max.txt", 8.0),
)

RENDER_CPU_COUNT_STRINGS = (
    ("0.15", 0.15),
    ("0.50", 0.5),
    ("1", 1.0),
    ("8", 8.0),
)

DELTA = 0.0001


def fixture(relative_path: str) -> str:
    path = os.path.join(FIXTURE_ROOT, relative_path)
    with open(path) as handle:
        lines = [line for line in handle if not line.startswith("#")]
    return "".join(lines).strip()


@contextmanager
def closed_world(
    *,
    reads: dict[str, str] | None = None,
    proc_paths: list[str] | None = None,
    nproc: int = NPROC_SENTINEL,
    clock_ticks: int = 100,
):
    mapping = dict(reads or {})
    paths = list(proc_paths or [])

    def fake_read(path: str) -> str | None:
        return mapping.get(path)

    with (
        patch.object(Usage, "read", side_effect=fake_read) as read_mock,
        patch("hirefire_resource.source.cpu.usage.glob.glob", return_value=paths),
        patch.object(Usage, "clock_ticks", return_value=clock_ticks),
        patch.object(Usage, "processor_count", return_value=nproc),
        patch.object(Usage, "process_seconds", return_value=None),
    ):
        yield read_mock


def test_cedar_basic_1x_fingerprint_not_host_nproc(monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with closed_world(
        reads={Usage.CEDAR_MEMORY_LIMIT: fixture("cedar/memory_limit_basic.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 1.0) < DELTA


def test_cedar_standard_2x_fingerprint_not_host_nproc(monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with closed_world(
        reads={Usage.CEDAR_MEMORY_LIMIT: fixture("cedar/memory_limit_standard_2x.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 2.0) < DELTA


def test_cedar_performance_dedicated_fingerprint_miss_falls_to_nproc(monkeypatch):
    for name in CEDAR_DEDICATED:
        monkeypatch.setenv("DYNO", "web.1")
        body = fixture(f"cedar/memory_limit_{name}.txt")
        with closed_world(
            reads={Usage.CEDAR_MEMORY_LIMIT: body},
            nproc=NPROC_SENTINEL,
        ) as read_mock:
            assert abs(Usage.available_cpus() - float(NPROC_SENTINEL)) < DELTA, (
                f"Cedar {name}: limit not in fingerprint map must fall through to nproc"
            )
            read_mock.assert_any_call(Usage.CEDAR_MEMORY_LIMIT)


def test_cedar_private_s_and_shield_s_one_gib_fingerprint_no_space_special_case(
    monkeypatch,
):
    monkeypatch.setenv("DYNO", "run.8256")
    with closed_world(
        reads={Usage.CEDAR_MEMORY_LIMIT: fixture("cedar/memory_limit_standard_2x.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 2.0) < DELTA


def test_cedar_dyno_unset_ignores_memory_fingerprint():
    with closed_world(
        reads={Usage.CEDAR_MEMORY_LIMIT: fixture("cedar/memory_limit_basic.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 8.0) < DELTA


def test_cedar_basic_formation_puma_master_and_worker_proc_sum():
    master = fixture("cedar/proc_basic_formation_puma_master.txt")
    worker = fixture("cedar/proc_basic_formation_puma_worker.txt")
    paths = ["/proc/2/stat", "/proc/50/stat"]

    with closed_world(
        reads={
            "/proc/2/stat": master,
            "/proc/50/stat": worker,
        },
        proc_paths=paths,
        clock_ticks=100,
    ):
        seconds, source = Usage.reading()
        assert source == "proc"
        assert abs(seconds - 53.13) < DELTA


def test_cedar_oneoff_zero_tick_ps_run_stays_on_proc():
    stat = fixture("cedar/proc_basic_oneoff_ps_run.txt")
    with closed_world(
        reads={"/proc/1/stat": stat},
        proc_paths=["/proc/1/stat"],
        clock_ticks=100,
    ):
        with patch.object(Usage, "process_seconds", return_value=99.0):
            seconds, source = Usage.reading()
            assert source == "proc"
            assert abs(seconds - 0.0) < DELTA


def test_fir_dyno_1c_0_5gb_cpu_stat_usage():
    with closed_world(
        reads={
            Usage.CGROUP_V2_USAGE: fixture("fir/dyno_1c_0_5gb_cpu_stat.txt"),
        }
    ):
        seconds, source = Usage.reading()
        assert source == "cgroup_v2"
        assert abs(seconds - 31663 / 1_000_000.0) < DELTA


def test_fir_cpu_max_beats_host_nproc(monkeypatch):
    monkeypatch.setenv("DYNO", "run-nss86zptrv-7fpx8")
    with closed_world(
        reads={
            Usage.CGROUP_V2_QUOTA: fixture("fir/dyno_1c_0_5gb_cpu_max.txt"),
        },
        nproc=96,
    ):
        assert abs(Usage.available_cpus() - 0.9) < DELTA


def test_fir_parametric_unique_entitlements(monkeypatch):
    monkeypatch.setenv("DYNO", "web-fir-1")
    for file, expected in FIR_CPU_MAX:
        with closed_world(
            reads={Usage.CGROUP_V2_QUOTA: fixture(f"fir/{file}")},
            nproc=96,
        ):
            assert abs(Usage.available_cpus() - expected) < DELTA, (
                f"Fir {file} should yield {expected}"
            )


def test_fir_dyno_set_with_cpu_max_does_not_use_cedar_memory_limit(monkeypatch):
    monkeypatch.setenv("DYNO", "run-nss86zptrv-7fpx8")
    with closed_world(
        reads={
            Usage.CGROUP_V2_QUOTA: fixture("fir/dyno_1c_0_5gb_cpu_max.txt"),
        },
        nproc=96,
    ):
        assert Usage.read(Usage.CEDAR_MEMORY_LIMIT) is None
        assert abs(Usage.available_cpus() - 0.9) < DELTA


def test_render_starter_cpu_stat_usage():
    with closed_world(
        reads={Usage.CGROUP_V2_USAGE: fixture("render/starter_cpu_stat.txt")}
    ):
        seconds, source = Usage.reading()
        assert source == "cgroup_v2"
        assert abs(seconds - 858_123 / 1_000_000.0) < DELTA


def test_render_free_cpu_max_beats_marketing_0_1_env(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.1")
    with closed_world(
        reads={Usage.CGROUP_V2_QUOTA: fixture("render/free_cpu_max.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 0.15) < DELTA


def test_render_free_render_cpu_count_without_cgroup(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.15")
    with closed_world(nproc=8):
        assert abs(Usage.available_cpus() - 0.15) < DELTA


def test_render_full_plan_matrix_cpu_max(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    for file, expected in RENDER_PLAN_MATRIX:
        with closed_world(
            reads={Usage.CGROUP_V2_QUOTA: fixture(f"render/{file}")},
            nproc=32,
        ):
            assert abs(Usage.available_cpus() - expected) < DELTA, (
                f"Render {file} should yield {expected}"
            )


def test_render_cpu_count_strings_without_cgroup(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    for raw, expected in RENDER_CPU_COUNT_STRINGS:
        monkeypatch.setenv("RENDER_CPU_COUNT", raw)
        with closed_world(nproc=32):
            assert abs(Usage.available_cpus() - expected) < DELTA, (
                f"RENDER_CPU_COUNT={raw!r} should yield {expected}"
            )


def test_render_quota_beats_misleading_render_cpu_count_low(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "0.1")
    with closed_world(
        reads={Usage.CGROUP_V2_QUOTA: fixture("render/starter_cpu_max.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 0.5) < DELTA


def test_render_quota_beats_misleading_render_cpu_count_high(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_CPU_COUNT", "8")
    with closed_world(
        reads={Usage.CGROUP_V2_QUOTA: fixture("render/starter_cpu_max.txt")},
        nproc=8,
    ):
        assert abs(Usage.available_cpus() - 0.5) < DELTA


def test_render_pro_ultra_cpu_max_beats_host_nproc_32(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    with closed_world(
        reads={Usage.CGROUP_V2_QUOTA: fixture("render/pro_ultra_cpu_max.txt")},
        nproc=32,
    ):
        assert abs(Usage.available_cpus() - 8.0) < DELTA
