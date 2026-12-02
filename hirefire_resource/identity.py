import os
import re

MAX_NAME_BYTES = 128
ONE_OFF_DYNOS = ("run", "release")


def resolve() -> str | None:
    return explicit() or heroku_dyno() or render_service()


def explicit() -> str | None:
    return env("HIREFIRE_SERVICE_NAME")


def heroku_dyno() -> str | None:
    dyno = env("DYNO")
    if dyno is None:
        return None

    if "." in dyno:
        name = dyno.partition(".")[0]
    else:
        name = re.sub(r"-[A-Za-z0-9]+-[A-Za-z0-9]+\Z", "", dyno)
    return presence(name)


def render_service() -> str | None:
    return env("RENDER_SERVICE_NAME")


def heroku_conflict() -> bool:
    explicit_name = explicit()
    dyno_name = heroku_dyno()
    return bool(
        explicit_name and dyno_name and explicit_name.lower() != dyno_name.lower()
    )


def one_off() -> bool:
    name = heroku_dyno()
    return name is not None and name.lower() in ONE_OFF_DYNOS


def platform_http_role() -> bool:
    return heroku_web_process() or render_web_service()


def heroku_web_process() -> bool:
    name = heroku_dyno()
    return name is not None and name.lower() == "web"


def render_web_service() -> bool:
    service_type = env("RENDER_SERVICE_TYPE")
    return service_type is not None and service_type.lower() == "web"


def env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    return presence(value.encode("utf-8", "surrogateescape").decode("utf-8", "replace"))


def presence(value: object | None) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped if stripped else None
