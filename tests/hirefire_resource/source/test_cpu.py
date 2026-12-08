from unittest.mock import patch

from freezegun import freeze_time

from hirefire_resource import HireFire
from hirefire_resource.buffer import Buffer
from hirefire_resource.source.cpu import CPU
from hirefire_resource.source.cpu.usage import Usage
from tests.helpers import at


def buffer():
    return HireFire.configuration.buffer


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
