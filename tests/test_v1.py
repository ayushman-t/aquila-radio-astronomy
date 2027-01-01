"""Search gate, short signal record, and the LIVE strip of a node that stopped."""
import os

import numpy as np
import pytest

from aquila import config, dsp, hline, mid


class Radio:
    """Noise with a pulse for 40 percent of every 5 ms, and one weak steady tone."""
    rate, center_hz, stopped, name = 5_000_000, 1420e6, False, "test"

    def __init__(self, amp, pulsed=True):
        self.amp, self.pulsed, self.rng = amp, pulsed, np.random.default_rng(5)

    def start(self, n, frame):
        self.n, self.k = n, 0

    def frames(self, frame):
        while self.k < self.n:
            t = (self.k + np.arange(frame)) / self.rate
            z = (self.rng.standard_normal(frame) + 1j * self.rng.standard_normal(frame)) / 2 ** 0.5
            if self.pulsed:
                z *= np.where(t % 0.005 < 0.002, 5.0, 1.0)
            z += self.amp * np.exp(2j * np.pi * 300e3 * t)
            self.k += frame
            yield z.astype(np.complex64)

    def to_complex(self, fr):
        return fr

    samples = to_complex

    def finish(self):
        return ""


def _tone(gate, pulsed):
    n = 1 << 18
    g = {"chans": 1024, "pick": hline.quiet_frames, "long": True} if gate else None
    wf, bw, _ = dsp.channelize(Radio(0.02, pulsed), n, 4, 2.5, 0.0, log=lambda m: None, gated=g)
    s = wf.mean(axis=0) / np.median(wf)
    ch = n // 2 + int(round(300e3 / bw))
    return s[ch - 2:ch + 3].max(), np.median(wf)


def test_search_gate_lifts_a_weak_tone_and_keeps_the_level():
    plain, _ = _tone(False, True)
    gated, level = _tone(True, True)
    clean, quiet = _tone(False, False)
    assert gated > 2 * plain
    assert abs(10 * np.log10(level / quiet)) < 0.3
    same, _ = _tone(True, False)
    assert same == pytest.approx(clean, rel=0.02)          # no pulses: nothing changes


def test_new_switches_are_off_by_default(tmp_path):
    adv = config.load(str(tmp_path / "c.json"))["advanced"]
    assert adv["blank_long"] is False and adv["mid_record"] is False
    assert adv["full_speed"] is True


def test_short_signal_record(tmp_path):
    rec = mid.Recorder(str(tmp_path), 1.0)
    src = Radio(0.05, False)
    src.start(5 * src.rate, 1 << 19)
    for fr in src.frames(1 << 19):
        rec.feed(fr, src.rate, src.center_hz)
        rec.work.join()
    rec.close()
    import time
    for _ in range(100):
        files = [f for f in os.listdir(tmp_path) if f.endswith("Z.npz")]
        if files:
            break
        time.sleep(0.05)
    d = np.load(tmp_path / files[0])
    assert d["db"].shape[1] == mid.CHANS and len(d["t"]) >= 4 and rec.skipped == 0
    ch = mid.CHANS // 2 + round(300e3 / (src.rate / mid.CHANS))
    assert abs(int(d["db"].mean(axis=0).argmax()) - ch) <= 1


def test_strip_says_not_live_when_the_node_is_off():
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton

    from aquila import gui
    app = QApplication.instance() or QApplication([])
    assert app is not None

    class Strip:
        LIVE_CSS, NOTLIVE_CSS = gui.Main.LIVE_CSS, gui.Main.NOTLIVE_CSS
        _set_live, _set_off = gui.Main._set_live, gui.Main._set_off

    s = Strip()
    s.sv_banner, s.sv_live = QLabel(), QPushButton()
    s.hl_banner, s.hl_live = QLabel(), QPushButton()
    s._set_live(s.hl_banner, s.hl_live, True, "latest scan A")
    s._set_live(s.sv_banner, s.sv_live, False, "block B")
    assert s.hl_banner.text() == "LIVE    latest scan A"
    old = s.sv_banner.text()
    s._set_off(True)
    assert s.hl_banner.text() == "NOT LIVE    latest scan A" and not s.hl_live.isEnabled()
    assert s.sv_banner.text() == old and s.sv_live.isEnabled()      # an old block stays as it is
    s._set_live(s.hl_banner, s.hl_live, True, "latest scan C")
    assert s.hl_banner.text() == "NOT LIVE    latest scan C"
    s._set_off(False)
    assert s.hl_banner.text() == "LIVE    latest scan C"


def test_ago():
    pytest.importorskip("PySide6")
    from aquila.gui import _ago
    ages = [_ago(s) for s in (300, 7200, 260000, float("inf"))]
    assert ages == ["5 min", "2 h", "3 days", "long"]


def test_hackrf_tool_is_found_in_its_own_folder(tmp_path, monkeypatch):
    from aquila import sdr
    exe = "hackrf_transfer" + (".exe" if os.name == "nt" else "")
    (tmp_path / "tools" / "hackrf").mkdir(parents=True)
    f = tmp_path / "tools" / "hackrf" / exe
    f.write_text("")
    f.chmod(0o755)
    monkeypatch.setattr(sdr.sys, "argv", [str(tmp_path / "app")])
    found = sdr.which("hackrf_transfer")
    assert found and os.path.normcase(found) == os.path.normcase(str(f))


def test_new_year_greeting_goes_by_itself():
    pytest.importorskip("PySide6")
    import time

    from aquila.gui import window_title

    def at(y, m, d):
        return window_title(time.mktime((y, m, d, 12, 0, 0, 0, 0, -1)))
    assert at(2026, 12, 31) == at(2027, 1, 31) == "Aquila Radio Astronomy    Happy New Year 2027!"
    assert at(2027, 2, 1) == at(2028, 1, 1) == at(2026, 1, 5) == "Aquila Radio Astronomy"
