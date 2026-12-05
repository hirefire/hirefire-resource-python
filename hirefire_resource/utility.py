import math

from hirefire_resource import identity
from hirefire_resource.errors import MissingQueueError
from hirefire_resource.log import quote


def round_half_up(value: float, ndigits: int = 0) -> float:
    factor = 10**ndigits
    return math.floor(value * factor + 0.5) / factor


def normalize_queues(*queues: object, allow_empty: bool) -> set[str]:
    names: set[str] = set()
    flat: list[object] = []
    for queue in queues:
        if isinstance(queue, (list, tuple)):
            flat.extend(queue)
        else:
            flat.append(queue)
    for queue in flat:
        name = "" if queue is None else str(queue).strip()
        if name:
            names.add(name)

    if names:
        return names
    if allow_empty:
        return set()
    raise MissingQueueError()


def redis_tls_options(url: str) -> dict[str, str]:
    if url.lower().startswith("rediss://") and identity.heroku_dyno() is not None:
        return {"ssl_cert_reqs": "none"}
    return {}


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
