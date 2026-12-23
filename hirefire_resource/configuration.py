import logging
import threading

from hirefire_resource import env, host, identity
from hirefire_resource._types import LoggerLike, Sampler
from hirefire_resource.buffer import Buffer
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.errors import DuplicateDynoError, MissingSamplerError
from hirefire_resource.log import Once, on_one_line, quote
from hirefire_resource.requests import Requests
from hirefire_resource.source.cpu import CPU
from hirefire_resource.source.http import HTTP
from hirefire_resource.source.job_queue import JobQueue
from hirefire_resource.source.job_queues import JobQueues

__all__ = [
    "Configuration",
    "DuplicateDynoError",
    "MissingSamplerError",
]


class Configuration:
    def __init__(self) -> None:
        self.job_queues = JobQueues()
        self.once = Once(self)
        self._buffer: Buffer | None = None
        self._requests: Requests | None = None
        self._dispatcher: Dispatcher | None = None
        self._token: str | None = None
        self._logger: LoggerLike | None = None
        self._mutex = threading.Lock()
        self._always_on_cpu: CPU | None = None
        self._always_on_http: HTTP | None = None
        self._request_source: HTTP | None = None
        self._request_source_generation = 0
        self._http_active = False

    @property
    def token(self) -> str | None:
        if self._token is not None:
            return env.clean(self._token)
        return env.get("HIREFIRE_TOKEN")

    @token.setter
    def token(self, value: str | None) -> None:
        with self._mutex:
            self._token = value
            self._request_source = None
            self._request_source_generation += 1

    @property
    def logger(self) -> LoggerLike:
        return self._logger or logging.getLogger("hirefire_resource")

    @logger.setter
    def logger(self, value: LoggerLike | None) -> None:
        self._logger = value

    def dyno(self, name: str, sampler: Sampler | None = None) -> None:
        name = self._coerce_name(name)

        if sampler is not None:
            if not callable(sampler):
                raise TypeError(
                    f"Invalid sampler {quote(sampler)} for config.dyno. "
                    "Pass a callable for job-queue metrics."
                )
            self._register(name, sampler)
            return

        if name.lower() == "web":
            self._warn_bare_web_dyno_once()
            return

        raise MissingSamplerError(
            f"config.dyno({quote(name)}) could not be resolved: it needs a sampler "
            "(job-queue metrics). Request queue time is always-on via platform web role "
            "or middleware traffic. CPU is always-on when process identity resolves. "
            'Bare config.dyno("web") is a no-op and can be removed.'
        )

    @property
    def buffer(self) -> Buffer:
        if self._buffer is None:
            with self._mutex:
                if self._buffer is None:
                    self._buffer = Buffer()
        return self._buffer

    @property
    def requests(self) -> Requests:
        if self._requests is None:
            with self._mutex:
                if self._requests is None:
                    self._requests = Requests()
        return self._requests

    @property
    def dispatcher(self) -> Dispatcher:
        if self._dispatcher is None:
            with self._mutex:
                if self._dispatcher is None:
                    self._dispatcher = Dispatcher(self)
        return self._dispatcher

    def stop_dispatcher(self, flush: bool = True) -> None:
        if self._dispatcher is not None:
            self._dispatcher.stop(flush=flush)

    def reset_request_source(self) -> None:
        with self._mutex:
            self._request_source = None
            self._request_source_generation += 1

    def http_name(self) -> str | None:
        return self.soft_identity()

    def mark_http_active(self) -> None:
        self._http_active = True

    def rqt_enabled(self) -> bool:
        # A server can load the app in a parent that only spawns the workers, as
        # `fastapi run` does. Its empty seconds would hide that every worker is stuck.
        return self._http_active or (
            identity.platform_http_role() and not host.multiprocessing_parent()
        )

    def samples_requests(self) -> bool:
        return self._request_source is not None or (
            self.token is not None and not identity.one_off()
        )

    def sample_request_queue_time(self, value: int) -> None:
        source = self._request_source
        if source is None:
            with self._mutex:
                generation = self._request_source_generation
            if not self.token or identity.one_off():
                return

            self.mark_http_active()
            source = self.http_source()
            if source is not None:
                source.sample(value)
            if self.dispatcher.start():
                self.reset_request_source()
            elif source is not None:
                with self._mutex:
                    if self._request_source_generation == generation:
                        self._request_source = source
        else:
            source.sample(value)
            if self.dispatcher.start():
                self.reset_request_source()

    def http_source(self) -> HTTP | None:
        name = self.http_name()
        if name is None:
            if self.token and (self._http_active or identity.platform_http_role()):
                self._warn_rqt_unresolved_once()
            return None

        if self._always_on_http is None or self._always_on_http.name != name:
            self._always_on_http = HTTP(name, self.buffer)
        return self._always_on_http

    def active_cpu_sources(self) -> list[CPU]:
        resolved = self.soft_identity()
        if resolved is None:
            self._warn_cpu_unresolved_once()
            return []

        if self._always_on_cpu is None or self._always_on_cpu.name != resolved:
            self._always_on_cpu = CPU(resolved, self.buffer)
        return [self._always_on_cpu]

    def reset_after_fork(self) -> None:
        if self._requests is not None:
            self._requests.reinit_after_fork()
        self._always_on_cpu = None
        self._always_on_http = None
        self.reset_request_source()

    def prefork_web_handoff(self) -> bool:
        return not self._http_active and identity.platform_http_role()

    def warn_plain_http_data_url_once(self, host: str | None) -> None:
        self.once.log(
            "warning",
            "plain_http_data_url",
            lambda: (
                "[HireFire] HIREFIRE_DATA_URL uses http, so the HireFire token "
                f"is sent to {host} in clear text. Use an https URL."
            ),
        )

    def soft_identity(self) -> str | None:
        self._warn_heroku_conflict_once()
        name = identity.resolve()
        if name is None:
            return None
        try:
            byte_len = len(name.encode("utf-8"))
        except UnicodeEncodeError:
            return None
        if byte_len <= identity.MAX_NAME_BYTES:
            return name
        self._warn_identity_name_too_long_once(name)
        return None

    def unlock_after_fork(self) -> None:
        self._mutex = threading.Lock()
        self.once.unlock_after_fork()

    def _coerce_name(self, name: object | None) -> str:
        coerced = "" if name is None else str(name).strip()

        if not coerced:
            raise ValueError(
                "config.dyno requires a dyno name as its first argument "
                f"(got {quote(name)})."
            )

        byte_len = len(coerced.encode("utf-8"))
        if byte_len > identity.MAX_NAME_BYTES:
            raise ValueError(
                f"config.dyno name exceeds {identity.MAX_NAME_BYTES} bytes (got {byte_len})."
            )

        return coerced

    def _register(self, name: str, sampler: Sampler) -> None:
        if self.job_queues.find_by_name(name) is not None:
            raise DuplicateDynoError(
                f"Duplicate declaration for {quote(name)}. Each dyno name takes one sampler."
            )

        self.job_queues.append(JobQueue(name, sampler))

    def _warn_identity_name_too_long_once(self, name: str) -> None:
        self.once.log(
            "error",
            "identity_name_too_long",
            lambda: (
                f"[HireFire] Process identity exceeds {identity.MAX_NAME_BYTES} bytes "
                f"({len(name.encode('utf-8'))}). Metrics under this identity are "
                "disabled until the name is shortened."
            ),
        )

    def _warn_bare_web_dyno_once(self) -> None:
        self.once.log(
            "warning",
            "bare_web_dyno",
            lambda: (
                '[HireFire] config.dyno("web") is deprecated. It does nothing. '
                "Request queue time is sampled automatically from HTTP traffic. "
                "You can remove this line. Leaving it does not break anything."
            ),
        )

    def _warn_rqt_unresolved_once(self) -> None:
        self.once.log(
            "warning",
            "rqt_unresolved",
            lambda: (
                "[HireFire] Request queue time samples dropped: process identity "
                "is unresolved. Set HIREFIRE_SERVICE_NAME or DYNO."
            ),
        )

    def _warn_heroku_conflict_once(self) -> None:
        if not identity.heroku_conflict():
            return
        self.once.log(
            "warning",
            "heroku_conflict",
            lambda: (
                "[HireFire] HIREFIRE_SERVICE_NAME "
                f"({on_one_line(identity.explicit() or '')}) does not "
                "match the Heroku DYNO prefix "
                f"({on_one_line(identity.heroku_dyno() or '')}). Heroku "
                "config vars are app-wide, so this makes every dyno identify as the "
                "same name. Set it inline per process in the Procfile, or unset it "
                "to use automatic detection."
            ),
        )

    def _warn_cpu_unresolved_once(self) -> None:
        self.once.log(
            "warning",
            "cpu_unresolved",
            lambda: (
                "[HireFire] CPU metrics disabled: process identity is unresolved. "
                "Set HIREFIRE_SERVICE_NAME or DYNO."
            ),
        )
