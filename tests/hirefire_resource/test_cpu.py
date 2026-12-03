import os
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from hirefire_resource import HireFire
from hirefire_resource.buffer import Buffer
from hirefire_resource.source.cpu import CPU
from hirefire_resource.source.cpu.usage import Usage
from tests.helpers import at


def buffer():
    return HireFire.configuration.buffer


def reading(mapping):
    return lambda path: mapping.get(path)


def test_first_sample_only_seeds_the_baseline():
    with (
        patch.object(Usage, "reading", return_value=(10.0, "cgroup_v2")),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            assert collector.sample() is None
        assert buffer().flush() == {}


def test_samples_go_to_the_buffer_it_was_given():
    own = Buffer()
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (0.5, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", own)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

    assert buffer().flush() == {}
    assert own.flush() == {"clock": {"cpu": {1001: 50.0}}}


def test_normalizes_by_fractional_available_cpus():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (0.25, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=0.5),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 50.0}


def test_second_sample_buffers_normalized_percentage():
    with (
        patch.object(
            Usage, "reading", side_effect=[(10.0, "cgroup_v2"), (10.5, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 50.0}


def test_sample_rounds_percentage_to_two_decimal_places():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (1.0 / 3.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 33.33}


def test_sample_rounds_exact_half_up_to_two_decimal_places():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (0.01125, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 1.13}


def test_zero_utilization_buffers_zero():
    with (
        patch.object(
            Usage, "reading", side_effect=[(10.0, "cgroup_v2"), (10.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 0.0}


def test_normalizes_by_available_cpus():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (1.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=4.0),
    ):
        collector = CPU("worker", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["worker"]["cpu"] == {1001: 25.0}


def test_clamps_to_100_percent():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (5.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1001: 100.0}


def test_negative_usage_delta_skips_and_reseeds_the_baseline():
    with (
        patch.object(
            Usage,
            "reading",
            side_effect=[(10.0, "cgroup_v2"), (5.0, "cgroup_v2"), (5.5, "cgroup_v2")],
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            assert collector.sample() is None
        with freeze_time(at(1002)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1002: 50.0}


def test_source_change_skips_and_reseeds_the_baseline():
    with (
        patch.object(
            Usage,
            "reading",
            side_effect=[(10.0, "process"), (11.0, "cgroup_v2"), (11.5, "cgroup_v2")],
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            assert collector.sample() is None
        with freeze_time(at(1002)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1002: 50.0}


def test_skips_sample_when_usage_unavailable():
    with (
        patch.object(Usage, "reading", return_value=(None, None)),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            assert collector.sample() is None
        assert buffer().flush() == {}


def test_non_positive_elapsed_delta_skips_the_sample():
    with (
        patch.object(
            Usage, "reading", side_effect=[(10.0, "cgroup_v2"), (10.5, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
            assert collector.sample() is None
        assert buffer().flush() == {}


def test_elapsed_delta_uses_the_monotonic_clock_not_wall_time():
    with (
        patch.object(
            Usage, "reading", side_effect=[(10.0, "cgroup_v2"), (10.5, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)), patch("time.monotonic", side_effect=[100.0, 101.0]):
            collector.sample()
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1000: 50.0}


def test_skips_sample_when_available_cpus_is_none():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (1.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=None),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            assert collector.sample() is None
        assert buffer().flush() == {}


def test_skips_sample_when_available_cpus_is_zero():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (1.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=0.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1001)):
            assert collector.sample() is None
        assert buffer().flush() == {}


def test_recovers_after_an_initially_unavailable_usage_source():
    with (
        patch.object(
            Usage,
            "reading",
            side_effect=[(None, None), (10.0, "cgroup_v2"), (10.5, "cgroup_v2")],
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            assert collector.sample() is None
        with freeze_time(at(1001)):
            assert collector.sample() is None
        with freeze_time(at(1002)):
            collector.sample()

        assert buffer().flush()["clock"]["cpu"] == {1002: 50.0}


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


def test_usage_is_divided_by_the_time_between_two_samples():
    with (
        patch.object(
            Usage, "reading", side_effect=[(0.0, "cgroup_v2"), (1.0, "cgroup_v2")]
        ),
        patch.object(Usage, "available_cpus", return_value=1.0),
    ):
        collector = CPU("clock", HireFire.configuration.buffer)
        with freeze_time(at(1000)):
            collector.sample()
        with freeze_time(at(1002)):
            collector.sample()

    assert buffer().flush() == {"clock": {"cpu": {1002: 50.0}}}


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
