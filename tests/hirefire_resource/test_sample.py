import math
from decimal import Decimal
from fractions import Fraction

import pytest

from hirefire_resource.sample import coerce_sample, format_sample_value


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, 0),
        (7, 7),
        (10**400, 10**400),
        (0.0, 0.0),
        (1.5, 1.5),
        (Decimal("2.5"), 2.5),
        (Decimal("0"), 0.0),
        (Fraction(1, 4), 0.25),
    ],
)
def test_a_number_of_zero_or_more_is_a_sample_of_the_type_the_wire_takes(
    value, expected
):
    sample = coerce_sample(value)

    assert sample == expected
    assert type(sample) is type(expected)


@pytest.mark.parametrize("value", [-0.0, Decimal("-0.0")])
def test_negative_zero_is_normalized_to_positive_zero(value):
    sample = coerce_sample(value)

    assert sample == 0.0
    assert type(sample) is float
    assert math.copysign(1.0, sample) == 1.0


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        None,
        b"3",
        [1],
        -1,
        -0.5,
        Decimal("-1"),
        Fraction(-1, 4),
        math.nan,
        math.inf,
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Fraction(10**400),
        1j,
    ],
)
def test_a_value_that_is_not_a_finite_number_of_zero_or_more_is_no_sample(value):
    assert coerce_sample(value) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("0", 0),
        (" 42\n", 42),
        ("\t7\r\n", 7),
        ("007", 7),
        ("010", 10),
        ("1.123", 1.123),
        ("1.50", 1.5),
        ("5.0", 5.0),
        ("1" + "0" * 400, 10**400),
    ],
)
def test_a_string_that_is_a_plain_decimal_number_is_that_number(text, expected):
    sample = coerce_sample(text)

    assert sample == expected
    assert type(sample) is type(expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        " ",
        "-1",
        "+5",
        ".5",
        "5.",
        "1e3",
        "0x10",
        "1_000",
        "NaN",
        "Infinity",
        "inf",
        "5 jobs",
        "1 2",
        "\u0663",
        "\u00a05",
        "1" + "0" * 400 + ".5",
        "1" * 5000,
    ],
)
def test_a_string_that_is_not_a_plain_decimal_number_is_no_sample(text):
    assert coerce_sample(text) is None


def test_a_rejected_value_is_named_with_its_type():
    assert format_sample_value("many") == 'str("many")'
    assert format_sample_value(None) == 'NoneType("None")'


def test_a_rejected_value_of_64_bytes_is_printed_in_full_and_a_longer_one_is_cut():
    assert format_sample_value("a" * 64) == 'str("' + "a" * 64 + '")'
    assert format_sample_value("a" * 65) == 'str("' + "a" * 64 + '…")'


def test_a_cut_inside_a_character_of_several_bytes_leaves_a_valid_text():
    assert format_sample_value("a" + "é" * 40) == 'str("a' + "é" * 31 + '\ufffd…")'


def test_a_value_that_cannot_be_printed_is_named_by_its_type_alone():
    class Unprintable:
        def __str__(self):
            raise RuntimeError("no text")

    assert format_sample_value(Unprintable()) == "Unprintable"


def test_a_rejected_value_redacts_url_credentials_before_truncation():
    secret = "s" * 80
    shown = format_sample_value(f"redis://user:{secret}@host:6379/0?password=pw")

    assert secret not in shown
    assert "pw" not in shown
    assert shown == 'str("redis://***@host:6379/0?***")'
