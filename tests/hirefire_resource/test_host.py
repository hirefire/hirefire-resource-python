import importlib
import multiprocessing
import os
import sys
import time
from multiprocessing.connection import wait
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hirefire_resource import host
from tests.helpers import fork_and_report


def test_outside_uwsgi_host_reports_false():
    assert host.uwsgi is None
    assert not host.under_uwsgi()
    assert not host.uwsgi_parent()


def test_the_uwsgi_module_that_the_server_embeds_is_found_at_import():
    embedded = SimpleNamespace(worker_id=lambda: 0)
    try:
        with patch.dict(sys.modules, {"uwsgi": embedded}):
            importlib.reload(host)
            assert host.uwsgi is embedded
            assert host.uwsgi_parent() is True
    finally:
        importlib.reload(host)

    assert host.under_uwsgi() is False


def test_a_local_uwsgi_file_on_sys_path_is_never_imported(tmp_path, monkeypatch):
    (tmp_path / "uwsgi.py").write_text("LOADED = True\n")
    importlib.invalidate_caches()
    try:
        with monkeypatch.context() as scoped:
            scoped.syspath_prepend(str(tmp_path))
            scoped.delitem(sys.modules, "uwsgi", raising=False)
            importlib.reload(host)
            assert "uwsgi" not in sys.modules
            assert host.uwsgi is None
            assert not host.under_uwsgi()
            assert not host.uwsgi_parent()
    finally:
        sys.modules.pop("uwsgi", None)
        importlib.reload(host)


@pytest.mark.parametrize(
    "loaded",
    [None, SimpleNamespace(), SimpleNamespace(worker_id=0)],
)
def test_an_already_loaded_uwsgi_module_without_callable_worker_id_is_ignored(loaded):
    try:
        with patch.dict(sys.modules, {"uwsgi": loaded}):
            importlib.reload(host)
            assert host.uwsgi is None
            assert not host.under_uwsgi()
            assert not host.uwsgi_parent()
    finally:
        importlib.reload(host)


def test_a_builtin_uwsgi_module_is_imported_when_not_yet_in_sys_modules(monkeypatch):
    embedded = SimpleNamespace(worker_id=lambda: 0)
    real_import = importlib.import_module
    calls = []

    def fake_import(name, package=None):
        calls.append(name)
        if name == "uwsgi":
            return embedded
        return real_import(name, package)

    try:
        with monkeypatch.context() as scoped:
            scoped.delitem(sys.modules, "uwsgi", raising=False)
            scoped.setattr(
                sys, "builtin_module_names", (*sys.builtin_module_names, "uwsgi")
            )
            scoped.setattr(importlib, "import_module", fake_import)
            importlib.reload(host)
            assert host.uwsgi is embedded
            assert host.under_uwsgi() is True
            assert host.uwsgi_parent() is True
    finally:
        importlib.reload(host)

    assert calls == ["uwsgi"]
    assert host.under_uwsgi() is False


def test_a_builtin_uwsgi_import_error_leaves_host_outside_uwsgi(monkeypatch):
    real_import = importlib.import_module

    def failing_import(name, package=None):
        if name == "uwsgi":
            raise ImportError("missing uwsgi")
        return real_import(name, package)

    try:
        with monkeypatch.context() as scoped:
            scoped.delitem(sys.modules, "uwsgi", raising=False)
            scoped.setattr(
                sys, "builtin_module_names", (*sys.builtin_module_names, "uwsgi")
            )
            scoped.setattr(importlib, "import_module", failing_import)
            importlib.reload(host)
            assert host.uwsgi is None
            assert not host.under_uwsgi()
            assert not host.uwsgi_parent()
    finally:
        importlib.reload(host)


def test_uwsgi_parent_ignores_a_non_callable_worker_id(monkeypatch):
    monkeypatch.setattr(host, "uwsgi", SimpleNamespace(worker_id=0))

    assert not host.under_uwsgi()
    assert not host.uwsgi_parent()


@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_a_process_is_a_multiprocessing_parent_while_a_child_runs(method):
    assert not host.multiprocessing_parent()

    child = multiprocessing.get_context(method).Process(target=time.sleep, args=(60,))
    child.start()
    try:
        assert host.multiprocessing_parent()
    finally:
        child.kill()
    wait([child.sentinel], timeout=10)

    assert not host.multiprocessing_parent()
    assert child._popen.returncode is None, "the child was reaped"
    child.join()


def test_a_forked_process_is_no_parent_of_the_children_that_it_inherited():
    child = multiprocessing.get_context("spawn").Process(target=time.sleep, args=(60,))
    child.start()
    try:
        assert host.multiprocessing_parent()
        assert fork_and_report(host.multiprocessing_parent) == "False"
    finally:
        child.kill()
        child.join()


class ClosedChild:
    _parent_pid = os.getpid()

    @property
    def sentinel(self):
        raise ValueError("process object is closed")


def test_a_child_that_is_closed_meanwhile_does_not_count(monkeypatch):
    monkeypatch.setattr(
        sys.modules["multiprocessing.process"], "_children", {ClosedChild()}
    )

    assert not host.multiprocessing_parent()


def test_a_process_that_never_loaded_multiprocessing_is_no_parent(monkeypatch):
    monkeypatch.delitem(sys.modules, "multiprocessing.process")

    assert not host.multiprocessing_parent()
