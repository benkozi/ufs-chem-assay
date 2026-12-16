"""Module-level constants live on one frozen, described pydantic model per
module (`<NAME>_CONVENTIONS = <Name>Conventions()`), never as loose
globals: every value is named, typed and described in one place.

What a module may still bind at its top level is listed below, each with
why: type aliases, loggers, process state, and the tables of objects the
CLI and the application registry dispatch through.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest
from pydantic import BaseModel

SRC = Path(__file__).resolve().parents[2]

# module (relative to src/) -> names bound at its top level that are not
# constants, each kind with its reason.
_TYPE_ALIASES = {
    "applications/cece/suite.py": {"_SweptEnum"},
    "applications/monetio/config.py": {"ScalarKwarg", "KwargValue"},
    "applications/ufs_weather_model/evaluate.py": {"AccountingFn"},
    "apptests.py": {"Clock"},
    "baselines/models.py": {"Action", "BaselineState"},
    "benchmarks.py": {"DriverResult", "RowT"},
    "cli/commands/__init__.py": {"Subparsers"},
    "cli/run_config/config.py": {"ResolveApplication"},
    "cli/run_config/sessions.py": {"_Section"},
    "cli/scheduler.py": {"Clock"},
    "combos.py": {"ParameterRow"},
    "report.py": {"TestResult"},
    "s3_sync.py": {"S3Uri"},
    "staging.py": {"Action"},
}
# Process state, not a constant: set_command() rebinds it.
_STATE = {"logs.py": {"_command"}}
# Tables of live objects (command modules, handlers, application adapters,
# an assertion spec) the harness dispatches through: objects, not values.
_OBJECTS = {
    "cli/main.py": {"COMMANDS", "HANDLERS"},
    "applications/registry.py": {"REGISTRY"},
    "applications/wm_tree/application.py": {"_CECE", "_CATCHEM"},
    "applications/monetio/application.py": {"_ASSERTION_SPEC"},
}
_LOGGERS = {"logger", "_logger"}


def _allowed(module: str) -> set[str]:
    return set().union(
        *(table.get(module, set()) for table in (_TYPE_ALIASES, _STATE, _OBJECTS))
    )


def _modules() -> list[Path]:
    return sorted(
        path for path in SRC.rglob("*.py") if "tests" not in path.relative_to(SRC).parts
    )


def _bound(tree: ast.Module) -> list[tuple[str, ast.expr]]:
    bound: list[tuple[str, ast.expr]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            bound += [
                (target.id, node.value)
                for target in node.targets
                if isinstance(target, ast.Name)
            ]
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            bound.append((node.target.id, node.value))
    return bound


def _is_conventions_singleton(name: str, value: ast.expr) -> bool:
    return (
        name.endswith("CONVENTIONS")
        and isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id.endswith("Conventions")
        and not value.args
        and not value.keywords
    )


def _singletons() -> list[tuple[str, str]]:
    found = []
    for path in _modules():
        for name, value in _bound(ast.parse(path.read_text())):
            if _is_conventions_singleton(name, value):
                module = ".".join(path.relative_to(SRC).with_suffix("").parts)
                found.append((module, name))
    return found


def test_no_loose_module_constants() -> None:
    loose = []
    for path in _modules():
        module = path.relative_to(SRC).as_posix()
        allowed = _allowed(module) | _LOGGERS
        for name, value in _bound(ast.parse(path.read_text())):
            if name.startswith("__") or name in allowed:
                continue
            if not _is_conventions_singleton(name, value):
                loose.append(f"{module}:{name}")
    assert not loose, f"module constants outside a conventions model: {loose}"


def test_allowlist_names_only_what_exists() -> None:
    # A stale entry would let a future constant of that name slip through.
    for table in (_TYPE_ALIASES, _STATE, _OBJECTS):
        for module, names in table.items():
            bound = {name for name, _ in _bound(ast.parse((SRC / module).read_text()))}
            assert names <= bound, (module, names - bound)


@pytest.mark.parametrize(("module", "name"), _singletons())
def test_conventions_are_frozen_strict_and_described(module: str, name: str) -> None:
    instance = getattr(importlib.import_module(module), name)
    model = type(instance)
    assert isinstance(instance, BaseModel)
    assert model.model_config.get("frozen") is True, model.__name__
    assert model.model_config.get("extra") == "forbid", model.__name__
    assert model.model_fields, model.__name__
    for field_name, field in model.model_fields.items():
        assert field.description, (model.__name__, field_name)
