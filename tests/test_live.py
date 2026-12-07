"""Binocular mode: the rows of the capture in progress, from the observer to the tab."""
import os
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

from aquila import api, config, dsp, hline, live, sdr


@pytest.fixture
def ring(monkeypatch):
    r = live.Ring()
    monkeypatch.setattr(live, "ring", r)
    return r


def _shape():
    return (1 + 0.5 * np.cos(np.linspace(-2, 2, live.CHANS))).astype(np.float32)


def _rows(ring, n, center, bump=False, t0=None, rng=None):
    """n rows a second apart (the times are set by hand, the test does not wait)."""
    rng = rng or np.random.default_rng(1)
    for _ in range(n):
        s = _shape() * (1 + 0.01 * rng.standard_normal(live.CHANS))
        if bump:
            s[600:620] *= 1.1
        before = len(ring.rows)
        ring.push(s, center, 3e6, 1.0)
        if t0 is not None and len(ring.rows) > before:
            t0[0] += 1.0
            ring.rows[-1]["t"] = t0[0]


def test_rows_keep_their_band_whatever_their_length(ring):
    ring.push(np.ones(1024), 1420e6, 2.048e6, 1.0)
    ring.push(np.ones(4096), 1420e6, 2.048e6, 1.0)
    ring.push(np.ones(500), 1420e6, 2.048e6, 1.0)
    rows = live.rows_from(ring.since(0))
    assert rows.size == 3 and rows["spec"].shape == (3, 1024)
    assert np.allclose(rows["df"], 2000.0)
    # channel i of a 1024 row is at centre + (i - 512) widths, as in a scan file
    assert rows["f0"][0] == 1420e6 - 1.024e6
    # four fine channels make one: its middle is one and a half fine channels up
    assert rows["f0"][1] == pytest.approx(1420e6 - 1.024e6 + 1.5 * 500.0)


def test_the_reference_phase_leaves_its_average_and_retunes_drop_a_row(ring):
    t = [1000.0]
    _rows(ring, 5, 1420.2e6, bump=True, t0=t)
    ring.phase(True)
    _rows(ring, 6, 1421.0e6, t0=t)
    ring.phase(False)
    ring.ref["t"] = t[0] + 0.5
    _rows(ring, 6, 1420.2e6, bump=True, t0=t)
    rows = live.rows_from(ring.since(0))
    assert rows["kind"].tolist() == ([live.REF_MEAN] + [live.SIG] * 5 + [live.REF] * 5
                                      + [live.SIG] * 5)
    assert rows["dt"][0] == 5.0
    # only what is newer is sent, the reference average too
    assert live.rows_from(ring.since(t[0] - 1.5))["kind"].tolist() == [live.SIG] * 2
    assert len(ring.since(0, limit=3)) == 4 * live.ROW.itemsize


def test_scope_shows_the_line_over_the_reference(ring):
    t = [1000.0]
    _rows(ring, 5, 1420.2e6, bump=True, t0=t)
    ring.phase(True)
    _rows(ring, 21, 1421.0e6, t0=t)
    ring.phase(False)
    ring.ref["t"] = t[0] + 0.5
    _rows(ring, 21, 1420.2e6, bump=True, t0=t)
    sc = live.Scope(span_s=60)
    assert sc.add(live.rows_from(ring.since(sc.last)))
    assert not sc.add(live.rows_from(ring.since(sc.last - 1)))       # nothing taken twice
    y = sc.spectrum(20)
    assert y[600:620].mean() == pytest.approx(10 * np.log10(1.1), abs=0.03)
    assert abs(np.median(y)) < 1e-6 and y[:590].std() < 0.03         # the band shape is gone
    x = sc.mhz()
    assert x[512] == pytest.approx(1420.2) and x[1] - x[0] == pytest.approx(3.0 / 1024)
    # a second for each row, empty while the reference was taken
    w = sc.waterfall()
    assert w.shape == (60, 1024)
    filled = np.isfinite(w[:, 0])
    assert filled[-20:].all() and not filled[-40:-20].any() and filled[-45:-40].all()
    assert w[-1, 600:620].mean() > 0.3
    secs, db = sc.power()
    assert secs[-1] == 0 and np.isnan(db).sum() == 1                 # the trace breaks once
    # without a reference the spectrum is the band as received
    sc.ref = None
    assert sc.spectrum(20).std() > 0.3


def test_a_carrier_only_in_the_reference_leaves_no_dip(ring):
    t = [1000.0]
    _rows(ring, 5, 1420.2e6, t0=t)
    ring.phase(True)
    _rows(ring, 41, 1421.0e6, t0=t)
    ring.phase(False)
    ring.ref["t"] = t[0] + 0.5
    ring.ref["spec"][0, 300:302] *= 3.0          # a carrier the reference tuning alone sees
    rng = np.random.default_rng(2)
    for _ in range(41):
        s = _shape() * (1 + 0.01 * rng.standard_normal(live.CHANS))
        s[450] *= 1.6                            # one on the sky, in the signal tuning
        s[600:620] *= 1.1                        # and the line
        ring.push(s, 1420.2e6, 3e6, 1.0)
        t[0] += 1.0
        ring.rows[-1]["t"] = t[0]
    sc = live.Scope(span_s=60)
    sc.add(live.rows_from(ring.since(0)))
    y = sc.spectrum(40)
    assert abs(y[298:304]).max() < 0.05          # without the fix: -4.8 dB
    assert y[450] == pytest.approx(10 * np.log10(1.6), abs=0.05)
    assert y[600:620].mean() == pytest.approx(10 * np.log10(1.1), abs=0.03)
    assert np.nanmin(sc.waterfall()[-30:, 298:304]) > -0.5


def test_a_reference_line_with_side_lines_leaves_no_hollow(ring):
    t = [1000.0]
    _rows(ring, 5, 1420.2e6, t0=t)
    ring.phase(True)
    _rows(ring, 41, 1421.0e6, t0=t)
    ring.phase(False)
    ring.ref["t"] = t[0] + 0.5
    for k, up in ((300, 3.0), (293, 1.5), (307, 1.3), (314, 1.2), (286, 1.1)):
        ring.ref["spec"][0, k:k + 4] *= up       # a line and its side lines, close together
    for _ in range(41):
        ring.push(_shape(), 1420.2e6, 3e6, 1.0)
        t[0] += 1.0
        ring.rows[-1]["t"] = t[0]
    sc = live.Scope(span_s=60)
    sc.add(live.rows_from(ring.since(0)))
    assert abs(sc.spectrum(40)[280:322]).max() < 0.05    # a plain median left a hollow here


def test_a_signal_right_beside_a_reference_dip_is_kept(ring):
    t = [1000.0]
    _rows(ring, 5, 1420.2e6, t0=t)
    ring.phase(True)
    _rows(ring, 41, 1421.0e6, t0=t)
    ring.phase(False)
    ring.ref["t"] = t[0] + 0.5
    ring.ref["spec"][0, 300:302] *= 3.0
    for _ in range(41):
        s = _shape()
        s[303] *= 1.5                            # on the sky, two channels from the dip
        ring.push(s, 1420.2e6, 3e6, 1.0)
        t[0] += 1.0
        ring.rows[-1]["t"] = t[0]
    sc = live.Scope(span_s=60)
    sc.add(live.rows_from(ring.since(0)))
    y = sc.spectrum(40)
    assert y[303] == pytest.approx(10 * np.log10(1.5), abs=0.05)
    assert abs(y[298:302]).max() < 0.05


def test_a_node_that_lags_leaves_no_empty_seconds(ring):
    t0 = [1000.0]
    _rows(ring, 30, 1420.4e6, t0=t0)
    for k, r in enumerate(ring.rows):
        r["t"] = 1000.0 + 2.2 * k            # a row every 2.2 s, as a slow node sends them
    sc = live.Scope(60)
    sc.add(live.rows_from(ring.since(0)))
    assert np.isfinite(sc.waterfall()[-60:, 0]).all()


def test_integration_counts_seconds_of_signal_not_of_the_clock(ring):
    t0 = [1000.0]
    _rows(ring, 40, 1420.4e6, t0=t0)
    for k, r in enumerate(ring.rows):
        r["t"] = 1000.0 + 2.2 * k            # a second of signal every 2.2 s
    sc = live.Scope(120)
    sc.add(live.rows_from(ring.since(0)))
    assert sc.recent(1).size == 1 and sc.recent(15).size == 15 and sc.recent(60).size == 40
    noise = [np.std(np.diff(sc.spectrum(n))) for n in (1, 4, 16)]
    assert noise[0] / noise[1] == pytest.approx(2.0, rel=0.25)
    assert noise[1] / noise[2] == pytest.approx(2.0, rel=0.25)
    sc.sig["t"][:30] -= 300.0                # the reference was taken before the last ten
    assert sc.recent(15).size == 10


def test_scope_starts_again_on_another_tuning(ring):
    t = [1000.0]
    _rows(ring, 4, 1420.2e6, t0=t)
    sc = live.Scope()
    sc.add(live.rows_from(ring.since(0)))
    assert sc.sig.size == 4
    _rows(ring, 3, 1296.0e6, t0=t)
    sc.add(live.rows_from(ring.since(sc.last)))
    assert sc.sig.size == 3 and sc.mhz()[512] == pytest.approx(1296.0)


def test_the_search_frames_make_one_row_a_second(ring):
    n, rate = 1 << 16, 250000.0
    rng = np.random.default_rng(0)
    z = (rng.standard_normal(n) + 1j * rng.standard_normal(n)
         + 5 * np.exp(2j * np.pi * 30000 * np.arange(n) / rate))
    X = np.fft.fft(z)
    p = X.real * X.real + X.imag * X.imag
    for _ in range(8):                    # 0.26 s each
        ring.feed(p, rate, 1420e6)
    rows = live.rows_from(ring.since(0))
    assert rows.size == 2 and rows["dt"][0] == pytest.approx(4 * n / rate)
    f = rows["f0"][0] + np.arange(live.CHANS) * rows["df"][0]
    assert abs(f[rows["spec"][0].argmax()] - (1420e6 + 30000)) <= rows["df"][0] / 2


def _cfg(tmp_path, **adv):
    cfg = config.load(str(tmp_path / "none.json"))
    cfg.update(sdr="synthetic", state_dir=str(tmp_path / "state"))
    cfg["advanced"].update(adv)
    return cfg


def test_a_search_block_and_a_scan_hand_in_their_rows(ring, tmp_path):
    cfg = _cfg(tmp_path)
    src = sdr.make(cfg)
    wf, chan_bw, row_s = dsp.channelize(src, 1 << 14, 4, 6.0, 0.5)
    assert wf is not None
    rows = live.rows_from(ring.since(0))
    assert 4 <= rows.size <= 6 and (rows["kind"] == live.SIG).all()
    assert rows["f0"][0] + 512 * rows["df"][0] == pytest.approx(src.center_hz)
    n = rows.size
    h = dict(hline.DEFAULTS)
    obs = hline.obs_parameters(cfg, src, h, duration=3)
    assert hline.observe(src, str(tmp_path / "s.dat"), obs)
    rows = live.rows_from(ring.since(0))[n:]
    scan = np.fromfile(str(tmp_path / "s.dat"), np.float32).reshape(-1, 1024)
    assert rows.size == 3 and np.array_equal(rows["spec"], scan)     # the very rows recorded


def test_a_search_that_blanks_pulses_shows_the_blanked_rows(ring, tmp_path):
    """With pulse blanking the live rows are the hydrogen rows' own spectra, so a burst
    the scan never sees is not on the screen either."""
    src = sdr.make(_cfg(tmp_path))
    gated = {"chans": 1024, "pick": hline.quiet_frames}
    wf, _, _ = dsp.channelize(src, 1 << 14, 4, 6.0, 0.5, gated=gated)
    assert wf is not None
    rows = live.rows_from(ring.since(0))
    assert 4 <= rows.size <= 6 and rows["dt"][0] == pytest.approx(1.0, abs=0.1)
    assert rows["f0"][0] + 512 * rows["df"][0] == pytest.approx(src.center_hz)
    # the same spectra the block's hydrogen rows are averaged from
    a = rows["spec"].mean(axis=0, dtype=np.float64)
    b = gated["rows"].mean(axis=0, dtype=np.float64)
    assert np.corrcoef(a, b)[0, 1] > 0.9
    assert np.median(a / b) == pytest.approx(1 / np.sum(np.hanning(1024) ** 2), rel=0.05)


def test_a_node_that_starts_again_takes_its_last_saved_reference(ring, tmp_path):
    cfg = _cfg(tmp_path)
    folder = tmp_path / "state" / "hline"
    folder.mkdir(parents=True)
    shape = _shape()
    for stamp, k in (("20261204_100000", 2.0), ("20261204_101700", 3.0)):
        np.tile(shape * k, (5, 1)).astype(np.float32).tofile(str(folder / f"obs_{stamp}_ref.dat"))
        (folder / f"obs_{stamp}_ref.header").write_text(
            "mjd=61378.4\nfrequency=1423400000.0\nbandwidth=3000000.0\nchannels=1024\nt_sample=1.0\n")
    (folder / "obs_20261204_103400_ref.dat").write_bytes(b"")        # one cut short: no header
    hline.HLine(cfg)
    assert ring.ref is None                                           # the newest cannot be read
    os.remove(str(folder / "obs_20261204_103400_ref.dat"))
    hline.HLine(cfg)
    assert ring.ref["kind"][0] == live.REF_MEAN and ring.ref["dt"][0] == 5.0
    assert np.allclose(ring.ref["spec"][0], shape * 3.0)
    assert ring.ref["df"][0] == pytest.approx(3e6 / 1024)
    sc = live.Scope(60)
    _rows(ring, 4, 1420.4e6, bump=True)
    sc.add(live.rows_from(ring.since(0)))
    y = sc.spectrum(4)
    assert abs(np.median(y)) < 1e-9 and np.ptp(y[:590]) < 0.3 and y[600:620].mean() > 0.3


class _Paced(sdr.Synthetic):
    """A fake receiver that takes real time, as a radio does, and counts its starts."""
    starts = 0

    def start(self, nsamples, frame_samples):
        self.starts += 1
        return super().start(nsamples, frame_samples)

    def read_frame(self):
        time.sleep(0.01)
        return super().read_frame()


def _wait(what, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end and not what():
        time.sleep(0.02)
    return what()


def test_between_blocks_the_receiver_runs_only_for_an_open_live_view(ring, tmp_path):
    src = _Paced(_cfg(tmp_path))
    peek = dsp.Peek(src)
    peek.begin()                               # nobody is watching
    time.sleep(0.7)
    peek.end()
    assert src.starts == 0 and not len(ring.rows)
    ring.since(0)                              # a live view asks
    peek.begin({"chans": 1024, "pick": hline.quiet_frames})
    assert _wait(lambda: len(ring.rows) >= 3)
    peek.end()
    assert src.starts == 1 and peek.thread is None
    rows = live.rows_from(ring.since(0))
    assert (rows["kind"] == live.SIG).all() and rows["dt"][0] == pytest.approx(1.0, abs=0.1)
    assert rows["f0"][0] + 512 * rows["df"][0] == pytest.approx(src.center_hz)
    n = len(ring.rows)
    time.sleep(0.3)
    assert len(ring.rows) == n                 # it is off: nothing more comes
    wf, _, _ = dsp.channelize(src, 1 << 14, 4, 2.0, 0.0)       # and the next block records
    assert wf is not None and src.starts == 2
    # the block's rows and the rows made between blocks are one picture: the same
    # frequencies and the same unit, though one comes from a transform 16 times longer
    both = live.rows_from(ring.since(0))
    assert len(set(both["f0"].tolist())) == 1 and len(set(both["df"].tolist())) == 1
    mid = slice(300, 480)                      # clear of the test tone and the centre
    level = both["spec"][:, mid].mean(axis=1)
    assert level[n:].mean() == pytest.approx(level[:n].mean(), rel=0.05)


def test_a_view_opened_during_the_search_gets_rows_and_a_stop_ends_it(ring, tmp_path):
    src = _Paced(_cfg(tmp_path))
    peek = dsp.Peek(src)
    peek.begin()
    time.sleep(0.2)
    ring.since(0)                              # the tab is opened while the block is searched
    assert _wait(lambda: len(ring.rows) >= 1)
    src.stop()                                 # the node is closing
    peek.end()
    n = len(ring.rows)
    time.sleep(0.3)
    assert len(ring.rows) == n
    peek.begin()                               # a stopped receiver is not started again
    assert peek.thread is None


def test_the_node_sends_the_rows_newer_than_a_time(ring, tmp_path):
    os.makedirs(tmp_path / "state")
    srv = api.serve(str(tmp_path / "state"), "127.0.0.1", 0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/live", timeout=5) as r:
            assert r.headers["X-Aquila-Live"] == "1" and r.read() == b""
        ring.push(np.ones(1024), 1420e6, 3e6, 1.0)
        time.sleep(0.02)
        mid = time.time()
        time.sleep(0.02)
        ring.push(np.ones(1024) * 2, 1420e6, 3e6, 1.0)
        with urllib.request.urlopen(base + "/live?after=0", timeout=5) as r:
            assert live.rows_from(r.read()).size == 2
        with urllib.request.urlopen(base + f"/live?after={mid:.3f}", timeout=5) as r:
            rows = live.rows_from(r.read())
        assert rows.size == 1 and rows["spec"][0, 0] == 2
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/live?after=x", timeout=5)
        assert e.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


HITS = ("utc,local,sky_freq_hz,drift_hz_s,snr,width_hz,coverage,thumb,sdr\n"
        "{a},x,1420000521,0.0341,27.45,4.8,8.4,a.png,hydrasdr\n"
        "{b},x,1420000598,-0.0682,56.68,9.5,12.4,b.png,hydrasdr\n"
        "{b},x,1420455600,0.15,35.26,4.8,10.4,b.png,hydrasdr\n")


def _stamp(t):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t))


def test_the_node_sends_what_the_search_found_since_a_time(ring, tmp_path):
    state = tmp_path / "state"
    os.makedirs(state)
    srv = api.serve(str(state), "127.0.0.1", 0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    now = int(time.time())
    try:
        with urllib.request.urlopen(base + "/live/hits", timeout=5) as r:     # no search yet
            assert r.headers["X-Aquila-Live"] == "1" and live.hits_from(r.read()).size == 0
        (state / "hits.csv").write_text(HITS.format(a=_stamp(now - 3000), b=_stamp(now - 600)))
        with urllib.request.urlopen(base + "/live/hits?after=0", timeout=5) as r:
            assert live.hits_from(r.read()).size == 3
        with urllib.request.urlopen(base + f"/live/hits?after={now - 1800}", timeout=5) as r:
            hits = live.hits_from(r.read())
        assert hits["t"].tolist() == [now - 600] * 2
        assert hits["mhz"][0] == pytest.approx(1420.000598)
        assert hits["snr"][1] == pytest.approx(35.26)
        assert hits["drift"][0] == pytest.approx(-0.0682)
        # a long table: only its end is read, a line cut there is not taken for a row
        with open(state / "hits.csv", "w") as f:
            f.write(HITS.splitlines()[0] + "\n")
            for i in range(4000):
                f.write(f"{_stamp(now - 5000 + i)},x,{1420000000 + i},0.1,20.0,4.8,9.0,p.png,rtl\n")
        with urllib.request.urlopen(base + "/live/hits?after=0", timeout=5) as r:
            hits = live.hits_from(r.read())
        assert hits.size == 200 and hits["t"][-1] == now - 5000 + 3999
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/live/hits?after=x", timeout=5)
        assert e.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_find_is_marked_once_on_its_channel_for_half_an_hour():
    now = 1_800_000_000
    hits = live.hits_from(HITS.format(a=_stamp(now - 3000), b=_stamp(now - 600)).encode())
    x = 1418.7 + np.arange(live.CHANS) * 3.0 / live.CHANS
    got = live.marks(hits, x, now)
    # the old find is not marked; of the two channels the new ones fall on, one mark each
    want = [int(round((m - x[0]) / (x[1] - x[0]))) for m in (1420.000598, 1420.4556)]
    assert [c for c, _ in got] == want
    assert got[0][1]["drift"] == pytest.approx(-0.0682)
    assert live.marks(hits, x[:300], now) == []                  # outside what is shown
    assert live.marks(hits[:0], x, now) == []
