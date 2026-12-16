"""Weather-model bias plots (plotting.render_wm_bias_plot): the 2-D field a
write-component file or a restart tile gives, the plot itself, and what is
skipped. Every map is drawn with no boundary geometry, so the tests pass
offline."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from PIL import Image

from cli.graph import TaskGraph
from cli.layout import RunLayout
from models.suite_config import BiasColorScale, Plotting
from plotting import (
    WmField,
    derive_bias_scales,
    render_wm_bias_plot,
    wm_bias_scale,
    wm_field,
)
from transfer.payload import payload_files


@pytest.fixture(autouse=True)
def no_natural_earth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cartopy.feature.NaturalEarthFeature.geometries", lambda _self: iter(())
    )


def _history(
    path: Path, offset: float = 0.0, *, level_offset_only: bool = True
) -> None:
    """A write-component file: tracer(time, pfull, grid_yt, grid_xt) with
    2-D lon/lat; `offset` is added to the lowest level (pfull -1) only."""
    values = np.ones((2, 3, 4, 5), dtype="float32")
    values[0, -1] += offset
    if not level_offset_only:
        values += offset
    lon, lat = np.meshgrid(
        np.linspace(0, 360, 5, endpoint=False), np.linspace(-80, 80, 4)
    )
    dataset = xr.Dataset(
        {
            "so2": (("time", "pfull", "grid_yt", "grid_xt"), values),
            "lon": (("grid_yt", "grid_xt"), lon),
            "lat": (("grid_yt", "grid_xt"), lat),
            "pressfc": (("time", "grid_yt", "grid_xt"), values[:, 0]),
            "phalf": (("phalf",), np.arange(4.0)),
            "label": (("grid_yt", "grid_xt"), np.full((4, 5), "x", dtype=object)),
            "odd": (("a", "b"), np.zeros((2, 2))),
        }
    )
    dataset["so2"].attrs["units"] = "ug/kg"
    dataset.to_netcdf(path, engine="netcdf4")


def _restart(path: Path, offset: float = 0.0) -> None:
    values = np.zeros((1, 3, 4, 5))
    values[0, -1] += offset
    xr.Dataset({"T": (("Time", "zaxis_1", "yaxis_1", "xaxis_1"), values)}).to_netcdf(
        path, engine="netcdf4"
    )


def test_a_history_field_is_the_first_time_and_lowest_level_on_lon_lat(
    tmp_path: Path,
) -> None:
    run, base = tmp_path / "run.nc", tmp_path / "base.nc"
    _history(run, 2.0)
    _history(base)
    with xr.open_dataset(run) as r, xr.open_dataset(base) as b:
        field = wm_field(r, b, "so2")
        assert isinstance(field, WmField)
        assert field.geographic
        assert field.diff.shape == (4, 5)
        assert np.allclose(field.diff, 2.0)  # pfull -1, time 0
        assert field.x is not None
        assert field.x.shape == (4, 5)
        assert field.label == "time 0, pfull -1"
        assert field.units == "[ug/kg]"
        surface = wm_field(r, b, "pressfc")
        assert isinstance(surface, WmField)
        assert surface.label == "time 0"


def test_a_restart_tile_is_on_index_axes(tmp_path: Path) -> None:
    run, base = tmp_path / "run.nc", tmp_path / "base.nc"
    _restart(run, 1.5)
    _restart(base)
    with xr.open_dataset(run) as r, xr.open_dataset(base) as b:
        field = wm_field(r, b, "T")
        assert isinstance(field, WmField)
        assert not field.geographic
        assert field.x is None
        assert np.allclose(field.diff, 1.5)
        assert field.label == "Time 0, zaxis_1 -1"
        assert field.units == "[unknown]"


@pytest.mark.parametrize(
    ("variable", "why"),
    [
        ("phalf", "not a 2-D field"),
        ("label", "not numeric"),
        ("odd", "dimensions ('a', 'b') are neither lon/lat nor a restart tile's"),
    ],
)
def test_a_field_that_cannot_be_drawn_is_skipped_with_why(
    tmp_path: Path, variable: str, why: str
) -> None:
    path = tmp_path / "f.nc"
    _history(path)
    with xr.open_dataset(path) as ds:
        assert wm_field(ds, ds, variable) == why


@pytest.mark.parametrize(
    "baseline",
    [np.array([["a", "b"], ["c", "d"]]), np.zeros((2, 2), "datetime64[ns]")],
)
def test_a_baseline_that_is_not_numeric_is_not_drawn(baseline: np.ndarray) -> None:
    dims = ("grid_yt", "grid_xt")
    run = xr.Dataset({"so2": (dims, np.zeros((2, 2)))})
    base = xr.Dataset({"so2": (dims, baseline)})
    assert wm_field(run, base, "so2") == "not numeric"


def test_render_writes_a_png_for_both_kinds_and_skips_the_rest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run, base = tmp_path / "run.nc", tmp_path / "base.nc"
    _history(run, 2.0)
    _history(base)
    out = tmp_path / "plots" / "atmf000.nc__so2.png"
    assert render_wm_bias_plot(
        run, base, "so2", wm_bias_scale("so2", 2.0, BiasColorScale.symlog), out
    )
    assert Image.open(out).format == "PNG"
    run_r, base_r = tmp_path / "run_r.nc", tmp_path / "base_r.nc"
    _restart(run_r, 1.0)
    _restart(base_r)
    out_r = tmp_path / "plots" / "RESTART__t.nc__T.png"
    assert render_wm_bias_plot(
        run_r, base_r, "T", wm_bias_scale("T", 1.0, BiasColorScale.symlog), out_r
    )
    assert out_r.is_file()
    with caplog.at_level(logging.INFO):
        assert not render_wm_bias_plot(
            run,
            base,
            "phalf",
            wm_bias_scale("phalf", 1.0, BiasColorScale.symlog),
            tmp_path / "x.png",
        )
    assert "not plotting phalf in run.nc: not a 2-D field" in caplog.text
    assert not (tmp_path / "x.png").exists()


def test_a_symlog_scale_draws_a_tile_with_a_norm(tmp_path: Path) -> None:
    run, base = tmp_path / "run.nc", tmp_path / "base.nc"
    _restart(run, 1.0)
    _restart(base)
    stats = pd.DataFrame({"variable": ["T"], "max_abs_diff": [1.0]})
    scale = derive_bias_scales(stats, Plotting(bias_scale=BiasColorScale.symlog))["T"]
    out = tmp_path / "T.png"
    assert render_wm_bias_plot(run, base, "T", scale, out)
    assert out.is_file()


def test_the_bias_scale_is_symmetric_at_the_difference() -> None:
    scale = wm_bias_scale("so2", 3.0, BiasColorScale.linear)
    assert (scale.vmin, scale.vmax) == (-3.0, 3.0)
    assert scale.floor is None
    assert wm_bias_scale("so2", 0.0, BiasColorScale.linear).vmax == 0.5


def test_a_symlog_bias_scale_keeps_the_maximum_and_puts_the_core_decades_below() -> (
    None
):
    # A few hotspot cells set the maximum: symlog keeps it exact (never
    # clipped) and shows differences down to max / 10**decades.
    scale = wm_bias_scale("dust4", 1000.0, BiasColorScale.symlog, decades=3)
    assert (scale.vmin, scale.vmax) == (-1000.0, 1000.0)
    assert scale.scale is BiasColorScale.symlog
    assert scale.floor == pytest.approx(1.0)


def test_wm_plots_never_ride_in_the_payload(tmp_path: Path) -> None:
    root = tmp_path / "root"
    run_dir = RunLayout(root_dir=root, run_id="01JRUN1").test_run_dir(
        None, "ufs-weather-model", None, "01JTESTRUN"
    )
    (run_dir / "wm-artifacts").mkdir(parents=True)
    (run_dir / "wm-artifacts" / "wm-summary.yaml").write_text("machine: ursa\n")
    (run_dir / "wm-plots" / "t").mkdir(parents=True)
    (run_dir / "wm-plots" / "t" / "a.png").write_bytes(b"png")
    graph = TaskGraph(run_id="01JRUN1", created_at=datetime.now(UTC), nodes={})
    found = [str(under) for _path, under in payload_files(root, graph, [root])]
    assert found == [
        "runs/01JRUN1/tests/ufs-weather-model/01JTESTRUN/wm-artifacts/wm-summary.yaml"
    ]
