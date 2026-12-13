import os

import pytest

from hirefire_resource import env

NAME = "HIREFIRE_ENV_TEST_VALUE"


def test_a_variable_that_is_not_set_reads_as_none(monkeypatch):
    monkeypatch.delenv(NAME, raising=False)

    assert env.get(NAME) is None


@pytest.mark.parametrize("value", ["", " ", "\t\n"])
def test_an_empty_or_blank_variable_reads_as_none(value, monkeypatch):
    monkeypatch.setenv(NAME, value)

    assert env.get(NAME) is None


def test_a_value_that_is_not_valid_utf8_is_read_with_the_replacement_character(
    monkeypatch,
):
    monkeypatch.setitem(os.environb, NAME.encode(), b" web\xff\xc3 ")

    assert env.get(NAME) == "web\ufffd\ufffd"


def test_clean_strips_and_coerces_a_given_value():
    assert env.clean("  tok \n") == "tok"
    assert env.clean(12) == "12"


@pytest.mark.parametrize("value", ["", " ", "\t\n", None])
def test_clean_reads_a_blank_or_missing_value_as_none(value):
    assert env.clean(value) is None


def test_a_value_is_read_without_its_surrounding_whitespace(monkeypatch):
    monkeypatch.setenv(NAME, "  web \n")

    assert env.get(NAME) == "web"


def test_clean_replaces_posix_surrogateescape_bytes_consistently_with_get():
    assert env.clean(" web\udcff\udcc3 ") == "web\ufffd\ufffd"
    assert env.clean("worker\ud800") == "worker\ud800"
