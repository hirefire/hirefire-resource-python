from hirefire_resource.log import quote


def rabbitmq_queue_missing(error: object, queue: str) -> bool:
    if getattr(error, "reply_code", None) != 404:
        return False
    reply_text = str(getattr(error, "reply_text", None) or "")
    if not reply_text.startswith("NOT_FOUND - no queue "):
        return False
    from hirefire_resource.hirefire import HireFire

    HireFire.configuration.once.log(
        "warning",
        "missing_queue",
        lambda: (
            f"[HireFire] RabbitMQ queue {quote(queue)} does not exist. "
            "It counts as 0 messages."
        ),
        key=queue,
    )
    return True
