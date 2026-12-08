import importlib
import sys
from types import SimpleNamespace
from unittest.mock import patch

from hirefire_resource import host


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
