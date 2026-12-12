from hirefire_resource.log import quote


def rabbitmq_queue_missing(error: object, queue: str) -> bool:
    if getattr(error, "reply_code", None) != 404:
        return False
    if "no queue " not in str(getattr(error, "reply_text", None) or ""):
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
