"""The Binocular tab: the readout under the mouse."""
import os

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from aquila import binocular, live  # noqa: E402


def _pane():
    app = QApplication.instance() or QApplication([])
    pane = binocular.BinocularPane()
    pane.resize(900, 700)
    rng = np.random.default_rng(3)
    rows = np.zeros(40, live.ROW)
    rows["t"] = 1000.0 + np.arange(40)
    rows["f0"], rows["df"], rows["dt"] = 1420.4e6 - 1.5e6, 3e6 / live.CHANS, 1.0
    rows["spec"] = 1 + 0.01 * rng.standard_normal((40, live.CHANS))
    rows["spec"][:, 700:704] *= 2.0                      # a signal 3 dB up
    pane._base, pane._note = "http://node", ""
    pane.scope.add(rows)
    pane.show()
    pane.draw()
    pane.grab()                                          # a plot knows its scale once painted
    app.processEvents()
    return pane


def test_the_readout_names_the_point_under_the_mouse():
    pane = _pane()
    x = pane.scope.mhz()
    hit = pane.pick(pane.sp_plot, x[701] + 0.0004, -5.0)
    assert hit[0] == x[701] and hit[1] == pytest.approx(3.0, abs=0.2)
    v = 299792.458 * (binocular.H_MHZ - x[701]) / binocular.H_MHZ
    assert hit[2] == f"{x[701]:.4f} MHz   {v:.0f} km/s   {hit[1]:.2f} dB"
    hit = pane.pick(pane.wf_plot, x[701], -0.5)          # the newest second
    assert hit[2].startswith(f"{x[701]:.4f} MHz   0 s ago   ") and hit[2].endswith(" dB")
    assert pane.pick(pane.wf_plot, x[701], -100.5)[2].endswith("no data")
    assert pane.pick(pane.pw_plot, -10.2, 0.0)[2].startswith("10 s ago   ")
    assert pane.pick(pane.sp_plot, x[0] - 1.0, 0.0) is None
    assert pane.pick(pane.pw_plot, -120.0, 0.0) is None  # no row there
    pane.close_down()


def test_the_readout_sits_on_the_point_and_goes_when_the_mouse_leaves():
    pane = _pane()
    w = pane.sp_plot
    tip, dot = pane._tips[w]
    vb = w.getPlotItem().vb
    x = pane.scope.mhz()
    pane._moved(w, vb.mapViewToScene(QPointF(float(x[701]), 0.0)))
    assert tip.isVisible() and dot.isVisible() and " MHz " in tip.text()
    on = w.mapFromScene(vb.mapViewToScene(QPointF(float(x[701]), float(pane._shown[1][701]))))
    assert abs(dot.x() + 4 - on.x()) <= 1 and abs(dot.y() + 4 - on.y()) <= 1
    assert tip.x() >= 0 and tip.x() + tip.width() <= w.width()
    pane._at[w] = None
    pane._readout(w)
    assert not tip.isVisible() and not dot.isVisible()
    pane.close_down()


def test_hide_band_edges_shows_only_what_the_filter_passes():
    app = QApplication.instance() or QApplication([])
    pane = binocular.BinocularPane()
    rng = np.random.default_rng(5)
    f = np.arange(live.CHANS) - live.CHANS / 2
    shape = 1.0 / (1.0 + (f / 380.0) ** 16) + 0.01          # a filter with a floor 20 dB down
    rows = np.zeros(30, live.ROW)
    rows["t"] = 1000.0 + np.arange(30)
    rows["f0"], rows["df"], rows["dt"] = 1420.2e6 - 2.5e6, 5e6 / live.CHANS, 1.0
    rows["spec"] = shape * (1 + 0.01 * rng.standard_normal((30, live.CHANS)))
    rows["spec"][:, 983] *= 6.0                              # a spur beyond the filter
    pane._base, pane._note = "http://node", ""
    pane.scope.add(rows)
    a, b = pane.scope.inside()
    assert 512 - 416 <= a <= 512 - 400 and 512 + 400 <= b <= 512 + 416    # 6 dB down at 407
    assert a % 8 == 0 and b % 8 == 0
    assert pane.edges.isChecked()
    pane.draw()
    x, y, wf = pane._shown[:3]
    full = pane.scope.mhz()
    assert x.size == b - a == y.size == wf.shape[1] and x[0] == full[a] and x[-1] == full[b - 1]
    assert full[983] > x[-1]                                 # the spur is not drawn
    pane.edges.setChecked(False)
    assert pane._shown[0].size == live.CHANS
    ref = np.zeros(1, live.ROW)                              # with a reference it is read from that
    ref["t"], ref["kind"], ref["df"], ref["spec"] = 1040.0, live.REF_MEAN, 5e6 / live.CHANS, shape
    pane.scope.add(ref)
    assert pane.scope.inside() == (a, b)
    pane.close_down()
    app.processEvents()


def test_right_click_copies_the_readout():
    pane = _pane()
    w = pane.sp_plot
    vb = w.getPlotItem().vb
    x = pane._shown[0]
    k = x.size // 2
    pane._copy_entry(w)
    assert vb.menu.actions()[0] is pane._copies[w] and not pane._copies[w].isVisible()
    pane._moved(w, vb.mapViewToScene(QPointF(float(x[k]), 0.0)))
    shown = pane._tips[w][0].text()
    pane._at[w] = None                       # the mouse leaves the plot for the menu
    pane._readout(w)
    pane._copy_entry(w)
    assert pane._copies[w].isVisible() and pane._copies[w].text() == f"Copy   {shown}"
    pane._copies[w].trigger()
    got = QApplication.clipboard().text()
    assert got == shown.replace("   ", ", ") and got.startswith(f"{x[k]:.4f} MHz, ")
    pane.close_down()


def test_search_hits_are_marked_only_when_asked_for():
    import time
    pane = _pane()
    x = pane.scope.mhz()
    assert not pane.finds.isChecked()
    hits = np.array([(time.time() - 600, x[701] + 0.0003, 0.15, 42.0)], live.HIT)
    pane._hits = hits
    pane.draw()
    assert pane._marks == [] and not pane.hit_text[0].isVisible()
    pane.edges.setChecked(False)
    pane.finds.setChecked(True)
    assert [c for c, _ in pane._marks] == [701]
    assert pane.hit_text[0].isVisible() and pane.hit_text[0].toPlainText() == "+0.15 Hz/s"
    assert not pane.hit_text[1].isVisible()
    hit = pane.pick(pane.sp_plot, x[702], 0.0)                 # near the mark: the find
    assert hit[0] == x[701]
    assert hit[2] == f"{hits['mhz'][0]:.6f} MHz   +0.15 Hz/s   SNR 42   10 min ago"
    assert " km/s " in pane.pick(pane.sp_plot, x[650], 0.0)[2]  # elsewhere: as before
    pane.finds.setChecked(False)
    assert pane._marks == [] and not pane.hit_text[0].isVisible()
    pane.close_down()
