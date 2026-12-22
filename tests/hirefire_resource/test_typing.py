import ast
import importlib
import inspect
import logging
from collections.abc import Iterator
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import get_args

import hirefire_resource
from hirefire_resource._types import LoggerLike, Sampler, SampleValue
from hirefire_resource.configuration import Configuration
from hirefire_resource.hirefire import HireFire
from hirefire_resource.source.job_queue import JobQueue


def _unwrap_classmethod(fn):
    raw = HireFire.__dict__[fn.__name__]
    inner = raw.__func__
    return inspect.unwrap(inner)


def test_py_typed_marker_is_shipped_next_to_the_package():
    marker = Path(hirefire_resource.__file__).resolve().parent / "py.typed"
    assert marker.is_file(), marker


def test_configure_has_inline_return_annotation():
    hints = inspect.get_annotations(_unwrap_classmethod(HireFire.configure))
    assert hints["return"] == Iterator[Configuration]


def test_boot_has_inline_return_annotation():
    hints = inspect.get_annotations(_unwrap_classmethod(HireFire.boot))
    assert hints["return"] is Configuration


def test_dyno_has_inline_parameter_and_return_annotations():
    hints = inspect.get_annotations(Configuration.dyno)
    assert hints["name"] is str
    assert hints["sampler"] == Sampler | None
    assert hints["return"] is None


def test_sampler_and_job_queue_accept_decimal_and_fraction():
    allowed = set(get_args(SampleValue))
    assert {float, Decimal, Fraction, str} <= allowed
    hints = inspect.get_annotations(JobQueue.sample)
    assert hints["return"] == SampleValue


def test_configuration_logger_setter_accepts_logger_like_and_none():
    setter = Configuration.logger.fset
    assert setter is not None
    hints = inspect.get_annotations(setter)
    assert hints["value"] == LoggerLike | None
    assert hints["return"] is None

    class CustomLogger:
        def info(self, msg: str) -> None:
            pass

        def warning(self, msg: str) -> None:
            pass

        def error(self, msg: str) -> None:
            pass

    configuration = Configuration()
    configuration.logger = logging.getLogger("hirefire_resource.test_typing")
    configuration.logger = CustomLogger()
    configuration.logger = None


def test_job_queue_macros_have_inline_annotations_in_source():
    root = Path(hirefire_resource.__file__).resolve().parent / "macro"
    paths = [root / "celery.py", root / "rq.py", root / "dramatiq.py"]
    found = 0
    for path in paths:
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not (
                node.name.startswith("job_queue")
                or node.name.startswith("async_job_queue")
            ):
                continue
            found += 1
            assert node.returns is not None, f"{path.name}:{node.name} missing return"
            assert node.args.vararg is not None, f"{path.name}:{node.name} *queues"
            assert node.args.vararg.annotation is not None, (
                f"{path.name}:{node.name} untyped *queues"
            )
            assert ast.unparse(node.args.vararg.annotation) == "QueueName", (
                f"{path.name}:{node.name} *queues must accept QueueName"
            )
            kwonly = {
                arg.arg: arg.annotation is not None for arg in node.args.kwonlyargs
            }
            assert kwonly, f"{path.name}:{node.name} missing keyword-only options"
            assert all(kwonly.values()), f"{path.name}:{node.name} untyped keyword-only"
    assert found == 16, found


def test_public_modules_declare_explicit_all_exports():
    expected = {
        "hirefire_resource": {"HireFire", "__version__"},
        "hirefire_resource.errors": {
            "DuplicateDynoError",
            "MissingQueueError",
            "MissingSamplerError",
            "RequestError",
            "SampleIncompleteError",
            "SampleNotReadyError",
        },
        "hirefire_resource.middleware.asgi": {"HireFireMiddleware"},
        "hirefire_resource.middleware.asgi.django": {"HireFireMiddleware"},
        "hirefire_resource.middleware.asgi.quart": {"HireFireMiddleware"},
        "hirefire_resource.middleware.asgi.starlette": {"HireFireMiddleware"},
        "hirefire_resource.middleware.wsgi.django": {"HireFireMiddleware"},
        "hirefire_resource.middleware.wsgi.flask": {"HireFireMiddleware"},
    }
    for module_name, required in expected.items():
        module = importlib.import_module(module_name)
        exported = set(getattr(module, "__all__", ()))
        assert required <= exported, f"{module_name} missing {required - exported}"
