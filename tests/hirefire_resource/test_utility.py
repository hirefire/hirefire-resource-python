import pytest

from hirefire_resource.errors import MissingQueueError
from hirefire_resource.utility import normalize_queues, round_half_up


def test_normalizes_none_and_numbers_to_a_string_set():
    assert normalize_queues(None, 1, "mailer", allow_empty=False) == {"1", "mailer"}
    assert normalize_queues(None, allow_empty=True) == set()


def test_strips_surrounding_whitespace():
    assert normalize_queues(" default ", "default", "mailer", allow_empty=False) == {
        "default",
        "mailer",
    }


def test_normalize_queues_requires_allow_empty():
    with pytest.raises(TypeError):
        normalize_queues("default")


def test_empty_queues_disallowed_raises():
    with pytest.raises(
        MissingQueueError,
        match="No queue was specified. Please specify at least one queue.",
    ):
        normalize_queues(allow_empty=False)
    with pytest.raises(MissingQueueError):
        normalize_queues("  ", "", allow_empty=False)


def test_drops_blank_entries():
    assert normalize_queues("default", "  ", allow_empty=False) == {"default"}


def test_flattens_one_level_of_nested_lists():
    assert normalize_queues(["a", "b"], "c", allow_empty=False) == {"a", "b", "c"}


def test_empty_queues_allowed():
    assert normalize_queues(allow_empty=True) == set()
    assert normalize_queues("  ", allow_empty=True) == set()
    assert normalize_queues("  ", "", allow_empty=True) == set()


def test_round_half_up_rounds_a_half_up_at_the_digits_asked_for():
    assert round_half_up(2.5) == 3.0
    assert round_half_up(2.4) == 2.0
    assert round_half_up(2.25, 1) == 2.3
    assert round_half_up(0.125, 2) == 0.13
    assert isinstance(round_half_up(2.5), float)
