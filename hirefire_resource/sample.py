import math
import numbers
import re

from hirefire_resource.log import quote, redact

_TEXT = re.compile(r"[ \t\r\n]*([0-9]+(?:\.[0-9]+)?)[ \t\r\n]*")


def coerce_sample(value: object) -> int | float | None:
    if isinstance(value, str):
        return _parse(value)
    if isinstance(value, bool) or not isinstance(value, numbers.Number):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None

    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return 0.0 if number == 0 else number


def _parse(text: str) -> int | float | None:
    match = _TEXT.fullmatch(text)
    if match is None:
        return None
    digits = match.group(1)
    if "." not in digits:
        try:
            return int(digits)
        except ValueError:
            return None
    number = float(digits)
    return number if math.isfinite(number) else None


def format_sample_value(value: object) -> str:
    try:
        text = type(value).__name__
        preview = redact(str(value))
        encoded = preview.encode("utf-8")
        if len(encoded) > 64:
            preview = encoded[:64].decode("utf-8", "replace") + "…"
        return f"{text}({quote(preview)})"
    except Exception:
        return type(value).__name__
