"""The stacked plot: the scans of many days put together by right ascension.

A dish that stays where it is sees the same sky once every sidereal day, four minutes
earlier each day by the clock. Stacked by right ascension the sky stays where it is and
the noise falls with the number of scans in a row."""
import os

import numpy as np
import pytest
from matplotlib.figure import Figure

from aquila import lsr, map3d

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
T0 = 1_794_000_000.0
VIEW = {"dish": {"az": 180.0, "el": 60.0}, "site": {"lat": 40.0, "lon": 10.0}}


def _week(every=600.0, days=7.0, noise=0.0, seed=1):
    """Scans of a line 2 dB high where the beam is at one right ascension, plus noise."""
    t = T0 + np.arange(0.0, days * 86400.0, every)
    ra = lsr.radec_of_dish(VIEW, t)[:, 0] / 15.0
    off = (ra - 6.0 + 12.0) % 24.0 - 12.0
    height = 2.0 * np.exp(-0.5 * (off / 0.5) ** 2)
    rows = np.zeros(t.size, map3d.ROW)
    rows["t"] = t
    rows["spec"] = height[:, None] * np.exp(-0.5 * ((map3d.V_MID + 4.0) / 6.0) ** 2)[None, :]
    rows["spec"] += np.random.default_rng(seed).normal(0.0, noise, rows["spec"].shape)
    return rows, ra


def test_the_days_stack_into_one_peak_at_its_right_ascension():
    rows, ra = _week()
    x, v, z, n, count, span = map3d.stack(rows, ra, 7, now=float(rows["t"].max()))
    assert n == rows.size and span == 7
    assert x.size == 96 and count.sum() == n and count.min() >= 5
    i, j = np.unravel_index(np.nanargmax(z), z.shape)
    assert abs(x[i] - 6.0) <= map3d.STACK_BIN_H
    assert abs(v[j] + 4.0) <= 2.0
    assert 1.9 < z[i, j] <= 2.0                      # as high as the scans measured it


def test_noise_falls_with_the_number_of_scans():
    rows, ra = _week(noise=0.1)
    x, v, z, n, count, _ = map3d.stack(rows, ra, 7, now=float(rows["t"].max()))
    quiet = np.abs(v) > 100
    left = float(np.nanstd(z[:, quiet]))
    # a median of n scans keeps about 1.25 / sqrt(n) of the noise
    assert left < 0.1 * 1.4 / np.sqrt(np.median(count))
    assert left > 0.1 * 0.9 / np.sqrt(np.median(count))


def test_a_node_that_scans_seldom_has_no_empty_rows():
    rows, ra = _week(every=1020.0, days=2.0)
    x, _, z, _, count, _ = map3d.stack(rows, ra, 7, now=float(rows["t"].max()))
    assert x.size == 48 and count.min() >= 1
    assert np.isfinite(z).any(axis=1).all()


def test_part_of_a_day_shows_only_the_sky_that_was_seen():
    rows, ra = _week(days=0.25)
    x, _, _, _, count, span = map3d.stack(rows, ra, 7, now=float(rows["t"].max()))
    assert span == 1 and 20 <= x.size <= 26 and count.min() >= 1


def test_too_few_scans_draw_nothing():
    rows, ra = _week()
    assert map3d.stack(rows[:2], ra[:2]) is None
    assert map3d.draw(Figure(), rows[:2], ra=ra[:2]) is None


@pytest.mark.parametrize("light", [True, False])
def test_drawn_along_right_ascension_with_a_readout(light):
    rows, ra = _week()
    fig2 = Figure()
    ax = map3d.draw(Figure(), rows, light=light, fig2=fig2, now=float(rows["t"].max()), ra=ra)
    assert ax.get_xlabel() == "Right ascension (h)"
    assert ax._aquila_note == f"{rows.size} scans of 7 days stacked"
    X, _, Z, _ = ax._aquila_surface
    assert 0.0 < X.min() < 0.5 and 23.5 < X.max() < 24.0
    assert abs(X[np.unravel_index(np.argmax(Z), Z.shape)] - 6.0) < 0.3
    b = ax._aquila_map_ax
    assert b.get_xlabel() == "Right ascension (h)"
    hit = map3d.pick_map(b, 6.1, -4.0)
    text = map3d.readout(*hit, ax)
    assert text.startswith("RA 6.12 h   -4 km/s   ") and text.endswith(" scans")
    # the plot of the days themselves reads as before
    ax = map3d.draw(Figure(), rows, light=light, fig2=Figure(), now=float(rows["t"].max()))
    assert ax.get_xlabel() == "Time" and ax._aquila_note == f"{rows.size} scans"
    days = ax._aquila_map_ax
    assert " scan" not in map3d.readout(*map3d.pick_map(days, days._aquila_map[0][0], 0.0), ax)


def test_dish_right_ascension_follows_the_sidereal_clock():
    t = T0 + np.array([0.0, map3d.SIDEREAL_S, 3600.0])
    rd = lsr.radec_of_dish(VIEW, t)
    assert rd.shape == (3, 2)
    assert abs(rd[1, 0] - rd[0, 0]) < 0.01                       # same sky a sidereal day on
    assert abs((rd[2, 0] - rd[0, 0]) % 360 - 15.04) < 0.05       # an hour on, an hour of sky
    assert np.allclose(lsr.of_dish(VIEW, t), lsr.of_dish(VIEW, t, rd))
    assert lsr.radec_of_dish({"dish": VIEW["dish"]}, t) is None


def test_stacked_tab_draws_both_plots():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from aquila import gui
    app = QApplication.instance() or QApplication([])
    rows, ra = _week()
    rd = lsr.radec_of_dish(VIEW, rows["t"])
    moved = lsr.shifted(rows, lsr.of_dish(VIEW, rows["t"], rd))
    p = gui.StackPane("empty")
    p.resize(1200, 700)
    p.show()
    app.processEvents()
    assert p._stack.currentWidget() is p.image
    p.set_rows(rows, moved, ra, "dish")
    app.processEvents()
    assert p._stack.currentWidget() is p.page
    assert p.raw.ax is not None and p.lsr.ax is not None
    assert p.raw.ax.get_ylabel() == "Velocity (km/s)"
    assert p.lsr.ax.get_ylabel() == "LSR velocity (km/s)"
    assert p.heading.text() == f"dish   {rows.size} scans of 7 days stacked"
    assert not p.grab().isNull()
    p.set_data(None)
    assert p._stack.currentWidget() is p.image
    p.close()
