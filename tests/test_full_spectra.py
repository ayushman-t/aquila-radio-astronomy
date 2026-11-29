"""save.full_spectra: every block's whole waterfall kept for a later re-analysis."""
import glob
import os
import tempfile
import time

import numpy as np

from aquila import config as cfgmod
from aquila import dsp
from aquila.sdr import Synthetic
from aquila.store import Store, load_full, pack_full
from aquila.survey import Survey


def _cfg(tmp, full=True):
    cfg = cfgmod.load(os.path.join(tmp, "c.json"))
    cfg.update(sdr="synthetic", sample_rate=250_000, state_dir=os.path.join(tmp, "s"))
    cfg["advanced"].update(n_chan=1 << 15, rows=6, dwell_s=3, settle_skip_s=0.2,
                           seti_min_chan=1024)
    cfg["save"]["plots"] = False
    cfg["save"]["full_spectra"] = full
    return cfg


def test_off_unless_asked():
    assert cfgmod.DEFAULTS["save"]["full_spectra"] is False
    tmp = tempfile.mkdtemp()
    s = Survey(_cfg(tmp, full=False), source=Synthetic(_cfg(tmp, full=False)))
    assert s.one_block()
    assert not os.path.exists(s.store.full_dir)


def test_pack_keeps_the_power():
    rng = np.random.default_rng(3)
    wf = (rng.chisquare(40, (5, 4096)) / 40 * 3.0e4).astype(np.float32)
    wf[:, 100] *= 500.0                               # a strong carrier
    wf[:, 200] = 0.0                                  # a dead channel
    logp, scale = pack_full(wf)
    assert logp.dtype == np.float16 and logp.nbytes == wf.nbytes // 2
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "x.npz")
    np.savez(p, log10_power=logp, scale=scale, utc="u", n_chan=4096)
    back, meta = load_full(p)
    ok = wf > 0
    assert np.abs(back[ok] / wf[ok] - 1).max() < 0.005
    assert back[:, 200].max() < 1e-20 * scale
    assert meta == {"utc": "u", "n_chan": 4096}


def test_block_is_saved_as_the_search_saw_it():
    tmp = tempfile.mkdtemp()
    cfg = _cfg(tmp)
    cfg["advanced"].update(rows=20, dwell_s=12, settle_skip_s=0.5, max_drift_hz_s=12.0,
                           snr_thresh=15.0)
    src = Synthetic(cfg, tone_offset_hz=-8000.0, drift_hz_s=6.0, tone_amp=0.04)
    s = Survey(cfg, source=src)
    assert s.one_block()
    files = glob.glob(os.path.join(s.store.full_dir, "*.npz"))
    assert len(files) == 1 and not glob.glob(os.path.join(s.store.full_dir, "*.tmp*"))
    wf, meta = load_full(files[0])
    adv = cfg["advanced"]
    assert wf.shape == (adv["rows"], adv["n_chan"]) and wf.dtype == np.float32
    assert meta["n_chan"] == adv["n_chan"] and meta["center_hz"] == src.center_hz
    assert meta["sdr"] == "synthetic" and meta["test_signal"] is False
    # the same search on the saved block finds the hit the node wrote down
    dsp.normalize(wf)
    blank = dsp.blank_set(adv["n_chan"], meta["chan_bw"], adv["dc_notch_hz"], [])
    wf[:, sorted(blank)] = 1.0
    hits = dsp.cluster_hits(dsp.drift_search(wf, meta["chan_bw"], meta["row_s"],
                                             adv["max_drift_hz_s"], adv["snr_thresh"], blank,
                                             log=lambda m: None))
    row = open(s.store.hits).read().strip().splitlines()[1].split(",")
    best = max(hits, key=lambda h: h["snr"])
    sky = dsp.sky_freq(meta["center_hz"], meta["n_chan"], meta["chan_bw"], best["chan"])
    assert abs(sky - float(row[2])) < 3 * meta["chan_bw"]
    assert abs(best["drift_hz_s"] - float(row[3])) < 0.2
    assert abs(best["snr"] / float(row[4]) - 1) < 0.05


def test_blocks_older_than_the_days_asked_go():
    tmp = tempfile.mkdtemp()
    st = Store(os.path.join(tmp, "s"))
    adv = dict(cfgmod.DEFAULTS["advanced"], free_floor_gb=0.0)
    packed = pack_full(np.ones((4, 5_000), np.float32))
    for day in range(1, 6):
        st.save_full(packed, {"utc": f"2026010{day}T000000Z"}, adv, days=2)
    # the block of the 5th keeps those of the two days before it
    assert sorted(os.listdir(st.full_dir)) == [f"2026010{d}T000000Z.npz" for d in (3, 4, 5)]
    st.save_full(packed, {"utc": "20260109T000000Z"}, adv, days=0)   # the new one always stays
    assert os.listdir(st.full_dir) == ["20260109T000000Z.npz"]


def test_oldest_go_first_when_the_drive_runs_short(monkeypatch):
    tmp = tempfile.mkdtemp()
    st = Store(os.path.join(tmp, "s"))
    adv = dict(cfgmod.DEFAULTS["advanced"], free_floor_gb=1.0)
    packed = pack_full(np.ones((4, 5_000), np.float32))
    # under the floor whenever five blocks are on the drive
    monkeypatch.setattr(st, "free_bytes", lambda: 0.9e9 if os.path.isdir(st.full_dir)
                        and len(os.listdir(st.full_dir)) >= 5 else 3.0e9)
    for h in range(5):
        st.save_full(packed, {"utc": f"20260101T0{h}0000Z"}, adv, days=30)
    assert sorted(os.listdir(st.full_dir)) == [f"20260101T0{h}0000Z.npz" for h in (1, 2, 3, 4)]


def test_blocks_a_day_from_the_block_table(tmp_path):
    from aquila.store import blocks_per_day, full_block_bytes
    p = tmp_path / "blocks.csv"
    assert blocks_per_day(str(p)) is None                            # no table yet
    rows = ["utc,local,thumb,hits,carriers,top_snr,center_hz"]
    for i in range(10):
        rows.append(f"20260101T00{i:02d}00Z,x,,0,0,0,1420000000")
    p.write_text("\n".join(rows) + "\n")
    assert blocks_per_day(str(p)) is None                            # ten minutes: too little
    rows = rows[:1]
    for i in range(200):                                             # one block every 6 minutes
        t = 1767225600 + i * 360
        rows.append(time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t)) + ",x,,0,0,0,1420000000")
    p.write_text("\n".join(rows) + "\n")
    assert abs(blocks_per_day(str(p)) - 240.0) < 0.5
    assert full_block_bytes(30, 1 << 20) // 10 ** 6 == 62


def test_no_room_no_file():
    tmp = tempfile.mkdtemp()
    st = Store(os.path.join(tmp, "s"))
    adv = dict(cfgmod.DEFAULTS["advanced"], free_floor_gb=1.0e9)
    try:
        st.save_full(pack_full(np.ones((2, 100), np.float32)), {"utc": "x"}, adv)
    except OSError:
        pass
    else:
        raise AssertionError("written with no room")
    assert not os.path.exists(st.full_dir)
