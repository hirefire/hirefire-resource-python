import os


def get(name: str) -> str | None:
    return clean(os.environ.get(name))


def clean(value: object | None) -> str | None:
    if value is None:
        return None
    text = str(value)
    if not text.isascii():
        try:
            text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        except UnicodeEncodeError:
            pass
    stripped = text.strip()
    return stripped if stripped else None
