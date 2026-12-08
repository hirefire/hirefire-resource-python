import importlib
import json
import os
import pkgutil
import subprocess
import sys

import hirefire_resource
from tests.helpers import missing_public_names


def test_every_name_that_a_module_declares_public_exists():
    missing = []
    for info in pkgutil.walk_packages(hirefire_resource.__path__, "hirefire_resource."):
        try:
            module = importlib.import_module(info.name)
        except ImportError:
            continue
        missing += missing_public_names(module)

    assert missing_public_names(hirefire_resource) + missing == []


def test_clean_import_and_reset_keep_configuration_and_logger_lazy_and_expose_public_surface():
    script = """
import importlib, json, logging, logging.config, threading
import hirefire_resource
import hirefire_resource.errors as errors
from hirefire_resource import HireFire, __version__

before_reset = {
    "configuration_is_none": HireFire._configuration is None,
    "logger_registered": "hirefire_resource" in logging.Logger.manager.loggerDict,
    "hirefire_threads": [
        t.name for t in threading.enumerate() if t.name.startswith("hirefire-")
    ],
}

HireFire.reset()
after_reset = {
    "configuration_is_none": HireFire._configuration is None,
    "logger_registered": "hirefire_resource" in logging.Logger.manager.loggerDict,
    "handoff_watch_is_none": HireFire._handoff_watch is None,
}

logging.config.dictConfig({"version": 1})
logger_disabled = logging.getLogger("hirefire_resource").disabled

removed = {}
for name in ("hirefire_resource.web", "hirefire_resource.worker"):
    try:
        importlib.import_module(name)
        removed[name] = True
    except ModuleNotFoundError:
        removed[name] = False

print(json.dumps({
    "before_reset": before_reset,
    "after_reset": after_reset,
    "logger_disabled": logger_disabled,
    "version": isinstance(__version__, str) and bool(__version__),
    "errors": sorted(errors.__all__),
    "removed": removed,
}))
"""
    env = {**os.environ, "HIREFIRE_TOKEN": "token", "DYNO": "web.1"}
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    payload = json.loads(result.stdout)
    assert payload["before_reset"] == {
        "configuration_is_none": True,
        "logger_registered": False,
        "hirefire_threads": [],
    }
    assert payload["after_reset"] == {
        "configuration_is_none": True,
        "logger_registered": False,
        "handoff_watch_is_none": True,
    }
    assert payload["logger_disabled"] is False
    assert payload["version"] is True
    assert payload["errors"] == [
        "DuplicateDynoError",
        "MissingQueueError",
        "MissingSamplerError",
        "RequestError",
        "SampleIncompleteError",
        "SampleNotReadyError",
    ]
    assert payload["removed"] == {
        "hirefire_resource.web": False,
        "hirefire_resource.worker": False,
    }
