import logging
import os
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from hirefire_resource import host, identity, plan
from hirefire_resource._types import LoggerLike
from hirefire_resource.configuration import Configuration
from hirefire_resource.dispatcher.session import Session
from hirefire_resource.log import format_error, safe_log


class _ConfigurationSlot:
    def __get__(self, instance: object, owner: type["HireFire"]) -> Configuration:
        configuration = owner._configuration
        if configuration is None:
            with owner._configuration_lock:
                configuration = owner._configuration
                if configuration is None:
                    configuration = Configuration()
                    owner._configuration = configuration
        return configuration


class HireFire:
    _configuration: Configuration | None = None
    _configuration_lock = threading.Lock()
    configuration = _ConfigurationSlot()
    _fork_hooks_installed: bool = False
    _handoff_lock = threading.Lock()
    _handed_over = False
    _handoff_watch: threading.Thread | None = None

    @classmethod
    @contextmanager
    def configure(cls) -> Iterator[Configuration]:
        yield cls.configuration
        cls._start_if_token()

    @classmethod
    def boot(cls) -> Configuration:
        with cls.configure():
            pass
        return cls.configuration

    @classmethod
    def reset(cls) -> None:
        with cls._handoff_lock:
            cls._handed_over = False
            cls._handoff_watch = None
            with cls._configuration_lock:
                previous, cls._configuration = cls._configuration, None
        if previous is not None:
            previous.stop_dispatcher()
            if previous._requests is not None:
                previous._requests.close()
        plan.release_macros(
            lambda: (
                previous.logger
                if previous is not None
                else logging.getLogger("hirefire_resource")
            )
        )

    @classmethod
    def after_fork_in_parent(cls) -> None:
        try:
            if identity.one_off():
                return
            if cls._configuration is None:
                return
            if _forked_for_a_job():
                return

            with cls._handoff_lock:
                configuration = cls._configuration
                if configuration is None or not configuration.prefork_web_handoff():
                    return
                if not (cls._handed_over or cls._has_active_dispatcher(configuration)):
                    return
                configuration.stop_dispatcher(flush=False)
                if configuration.token:
                    cls._handed_over = True
                    if hasattr(os, "waitid"):
                        cls._handoff_watch = cls._handoff_watch or cls._watch_handoff()
        except Exception as error:
            safe_log(
                cls._logger(),
                "error",
                f"[HireFire] After-fork parent stop failed: {format_error(error)}",
            )

    @classmethod
    def after_fork_in_child(cls) -> None:
        try:
            handed_over = cls._handed_over
            cls._configuration_lock = threading.Lock()
            cls._handoff_lock = threading.Lock()
            cls._handed_over = False
            cls._handoff_watch = None
            configuration = cls._configuration
            if configuration is None:
                plan.reinit_macros_after_fork(
                    lambda: logging.getLogger("hirefire_resource")
                )
                return
            active = handed_over or cls._has_active_dispatcher(configuration)
            configuration.unlock_after_fork()
            configuration.dispatcher.abandon_inherited_state()
            if (
                active
                and configuration.prefork_web_handoff()
                and not identity.one_off()
                and configuration.token
                and not _forked_for_a_job()
            ):
                plan.attach_macros(lambda: configuration.logger)
                configuration.dispatcher.start()
        except Exception as error:
            safe_log(
                cls._logger(),
                "error",
                f"[HireFire] After-fork restart failed: {format_error(error)}",
            )

    @classmethod
    def install_fork_hooks(cls) -> None:
        if cls._fork_hooks_installed:
            return
        if not hasattr(os, "register_at_fork"):
            return
        cls._fork_hooks_installed = True
        os.register_at_fork(
            after_in_parent=cls.after_fork_in_parent,
            after_in_child=cls.after_fork_in_child,
        )

    @classmethod
    def _start_if_token(cls, configuration: Configuration | None = None) -> None:
        configuration = cls.configuration if configuration is None else configuration
        if not configuration.token:
            return
        plan.attach_macros(lambda: configuration.logger)
        if identity.one_off() or _forked_for_a_job():
            return
        if host.uwsgi_parent():
            configuration.once.log(
                "warning",
                "uwsgi_parent",
                lambda: (
                    "[HireFire] uWSGI loaded the app in its parent process, so the "
                    "dispatcher starts on the first request of each worker. Run uWSGI "
                    "with --lazy-apps to start it when a worker boots. "
                    "uWSGI is not a tested server."
                ),
            )
            return
        configuration.dispatcher.start()

    @classmethod
    def _watch_handoff(cls) -> threading.Thread:
        thread = threading.Thread(
            target=cls._wait_for_children, name="hirefire-handoff", daemon=True
        )
        thread.start()
        return thread

    @classmethod
    def _wait_for_children(cls) -> None:
        try:
            while not cls._handoff_settled():
                time.sleep(Session.TICK)
        except Exception as error:
            current = threading.current_thread()
            with cls._handoff_lock:
                if cls._handoff_watch is current:
                    cls._handoff_watch = None
            safe_log(
                cls._logger(),
                "error",
                f"[HireFire] After-fork resume failed: {format_error(error)}",
            )

    @classmethod
    def _handoff_settled(cls) -> bool:
        current = threading.current_thread()
        with cls._handoff_lock:
            if cls._handoff_watch is not current:
                return True
            configuration = cls._configuration
            if (
                cls._handed_over
                and configuration is not None
                and not configuration.dispatcher.running()
            ):
                if cls._children_left():
                    return False
                cls._start_if_token(configuration)
            cls._handed_over = False
            cls._handoff_watch = None
            return True

    @classmethod
    def _logger(cls) -> LoggerLike:
        configuration = cls._configuration
        return (
            configuration.logger
            if configuration is not None
            else logging.getLogger("hirefire_resource")
        )

    @staticmethod
    def _has_active_dispatcher(configuration: Configuration) -> bool:
        dispatcher = configuration._dispatcher
        if dispatcher is None:
            return False
        if dispatcher._stopping:
            return True
        session = dispatcher._session
        return session is not None and session.live()

    @staticmethod
    def _children_left() -> bool:
        posix: Any = os
        try:
            posix.waitid(posix.P_ALL, 0, posix.WEXITED | posix.WNOHANG | posix.WNOWAIT)
        except ChildProcessError:
            return False
        return True


_JOB_FORKERS = ("rq.worker", "billiard.")


def _forked_for_a_job() -> bool:
    return any(
        str(frame.f_globals.get("__name__", "")).startswith(_JOB_FORKERS)
        for frame, _line in traceback.walk_stack(None)
    )


HireFire.install_fork_hooks()
