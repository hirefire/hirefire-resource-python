import logging

from hirefire_resource.macro.helpers.rabbitmq import rabbitmq_queue_missing


class FakeChannelError(Exception):
    def __init__(self, reply_code: int, reply_text: str) -> None:
        self.reply_code = reply_code
        self.reply_text = reply_text


def test_a_404_no_queue_error_is_recognized_and_warns_once_per_queue(caplog):
    error = FakeChannelError(404, "NOT_FOUND - no queue 'missing' in vhost '/'")

    assert rabbitmq_queue_missing(error, "missing") is True
    assert rabbitmq_queue_missing(error, "missing") is True
    assert rabbitmq_queue_missing(error, "other") is True
    assert rabbitmq_queue_missing(error, "other") is True
    assert [record.getMessage() for record in caplog.records] == [
        '[HireFire] RabbitMQ queue "missing" does not exist. It counts as 0 messages.',
        '[HireFire] RabbitMQ queue "other" does not exist. It counts as 0 messages.',
    ]
    assert [record.levelno for record in caplog.records] == [
        logging.WARNING,
        logging.WARNING,
    ]


def test_other_errors_are_not_treated_as_a_missing_queue(caplog):
    caplog.set_level(logging.WARNING)

    assert rabbitmq_queue_missing(FakeChannelError(403, "ACCESS_REFUSED"), "q") is False
    assert (
        rabbitmq_queue_missing(
            FakeChannelError(404, "NOT_FOUND - no exchange 'x'"), "q"
        )
        is False
    )
    assert (
        rabbitmq_queue_missing(
            FakeChannelError(
                404,
                "NOT_FOUND - home node 'rabbit@b' of durable queue "
                "'no queue jobs' in vhost '/' is down or inaccessible",
            ),
            "no queue jobs",
        )
        is False
    )
    assert (
        rabbitmq_queue_missing(
            FakeChannelError(404, "NOT_FOUND - no exchange 'no queue jobs'"),
            "no queue jobs",
        )
        is False
    )
    assert rabbitmq_queue_missing(RuntimeError("boom"), "q") is False
    assert caplog.records == []
