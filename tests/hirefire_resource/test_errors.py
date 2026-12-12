import pytest

from hirefire_resource.errors import (
    DuplicateDynoError,
    MissingQueueError,
    MissingSamplerError,
    RequestError,
    SampleIncompleteError,
    SampleNotReadyError,
)


@pytest.mark.parametrize(
    "error_class",
    [
        DuplicateDynoError,
        MissingQueueError,
        MissingSamplerError,
        RequestError,
        SampleIncompleteError,
        SampleNotReadyError,
    ],
)
def test_every_error_class_subclasses_exception(error_class):
    assert issubclass(error_class, Exception)


def test_sample_not_ready_error_subclasses_sample_incomplete_error():
    assert issubclass(SampleNotReadyError, SampleIncompleteError)


def test_missing_queue_error_has_default_message():
    error = MissingQueueError()

    assert str(error) == "No queue was specified. Please specify at least one queue."


@pytest.mark.parametrize(
    "error_class",
    [
        DuplicateDynoError,
        MissingSamplerError,
        RequestError,
        SampleIncompleteError,
        SampleNotReadyError,
    ],
)
def test_error_classes_preserve_custom_messages(error_class):
    error = error_class("custom error detail")

    assert str(error) == "custom error detail"
