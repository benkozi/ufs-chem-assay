"""The enumeration core's records are frozen, described pydantic models, and
no module of the harness (or its tests) reaches for dataclasses."""

from __future__ import annotations

import ast
from enum import StrEnum
from pathlib import Path

import pytest
from pydantic import ValidationError

from combos import Combo, Dimension, enumerate_combos
from models.base import StrictModel

SRC = Path(__file__).resolve().parents[2]


class _Algo(StrEnum):
    A = "a"
    B = "b"


def _apply(config: object, value: StrEnum) -> None:
    del config, value


def _dimension() -> Dimension:
    return Dimension(
        target="MACCITY",
        field="mapalgo",
        tag="map",
        apply=_apply,
        group="stream",
        key="MACCITY",
        index=0,
    )


def test_no_dataclasses_anywhere_in_src() -> None:
    users = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.ImportFrom) and node.module == "dataclasses") or (
                isinstance(node, ast.Import)
                and any(alias.name == "dataclasses" for alias in node.names)
            ):
                users.append(path.relative_to(SRC).as_posix())
    assert not users, f"use a pydantic model, not dataclasses: {users}"


@pytest.mark.parametrize("model", [Dimension, Combo])
def test_records_are_frozen_described_strict_models(model: type[StrictModel]) -> None:
    assert issubclass(model, StrictModel)
    assert model.model_config.get("frozen") is True
    for name, field in model.model_fields.items():
        assert field.description, (model.__name__, name)


def test_a_combo_is_frozen_hashable_and_rebound_by_copy() -> None:
    dim = _dimension()
    combo = Combo(values=((dim, _Algo.A),), combo_id="01JCOMBO00000000000000000A")
    with pytest.raises(ValidationError):
        combo.combo_id = "other"  # type: ignore[misc]
    assert hash(combo) == hash(Combo(values=((dim, _Algo.A),), combo_id=combo.combo_id))
    rebound = combo.model_copy(update={"combo_id": "01JCOMBO00000000000000000B"})
    assert rebound.combo_id == "01JCOMBO00000000000000000B"
    assert rebound.name == combo.name == "MACCITY.map-a"


def test_a_dimension_keeps_its_apply_callable() -> None:
    assert _dimension().apply is _apply
    with pytest.raises(ValidationError):
        Dimension(**{**_dimension().model_dump(), "apply": "not callable"})


def test_enumeration_keeps_the_enum_members() -> None:
    combos = enumerate_combos([(_dimension(), (_Algo.A, _Algo.B))])
    assert [value for combo in combos for _, value in combo.values] == [
        _Algo.A,
        _Algo.B,
    ]
    assert all(
        isinstance(value, _Algo) for combo in combos for _, value in combo.values
    )
