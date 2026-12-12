import os


def get(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    return clean(value.encode("utf-8", "surrogateescape").decode("utf-8", "replace"))


def clean(value: object | None) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped if stripped else None
