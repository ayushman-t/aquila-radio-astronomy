# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""The signal chain. Streaming channelizer, per-channel median normalisation,
integer-shift de-Doppler search, hit clustering. Pure numpy, memory bounded."""
import threading

import numpy as np
from scipy.ndimage import uniform_filter1d

from . import live, mid


def channelize(src, n_chan, rows, dwell_s, settle_skip_s, log=print, raw_sink=None,
               gated=None):
    """Stream one dwell of IQ through the FFT into a fixed (rows x n_chan) waterfall.
    Returns (waterfall fftshifted, chan_bw_hz, row_s) or (None, None, None).

    gated, a dict with "chans" and "pick", asks for a second product from the same
    samples: each long frame cut into short ones of chans samples, only those pick keeps
    averaged. It is left in gated["rows"] (rows x chans), the share kept in gated["kept"].
    With gated["long"] the waterfall is made from the same quiet moments; without it the
    waterfall is not touched."""
    rate = src.rate
    total_ffts = int((dwell_s * rate) // n_chan)
    skip_ffts = int((settle_skip_s * rate) // n_chan)
    fpr = max(1, (total_ffts - skip_ffts) // rows)
    row_s = fpr * n_chan / rate
    nsamples = (skip_ffts + fpr * rows) * n_chan

    src.start(nsamples, n_chan)
    win = np.hanning(n_chan).astype(np.float32)
    wsum = float(np.dot(win, win))
    wf = np.zeros((rows, n_chan), dtype=np.float32)
    short = int(gated["chans"]) if gated else 0
    if short and n_chan % short:
        short = 0
    if short:
        swin = np.hanning(short).astype(np.float32)
        swsum = float(np.dot(swin, swin))
        srows = np.zeros((rows, short), dtype=np.float64)
        kept = []
    gen = src.frames(n_chan)
    live.ring.begin()
    if mid.rec is not None:
        mid.rec.drop()
    tuned = float(getattr(src, "center_hz", 0.0))

    def next_frame():
        return next(gen, None)

    for _ in range(skip_ffts):
        if next_frame() is None:
            break
    measured = False
    for r in range(rows):
        for _ in range(fpr):
            fr = next_frame()
            if fr is None:
                err = src.finish()
                if not src.stopped:
                    log("SDR ended early: " + (err.strip()[-200:] or "no output"))
                return None, None, None
            if raw_sink is not None:
                raw_sink.write(fr)
            z = src.to_complex(fr)
            if r == 0 and not measured:
                src.input_rms = input_rms(z)
                measured = True
            if short:
                fs = z.reshape(-1, short)
                keep = gated["pick"](fs)
                kept.append(float(keep.mean()))
            if short and gated.get("long") and not keep.all():
                # the long transform of the quiet moments only: the bursts are silenced
                # with soft edges, and the level set right for the time taken out
                w = win * _soft_mask(keep, short)
                X = np.fft.fft(z * w)
                p = (X.real * X.real + X.imag * X.imag) * (wsum / float(np.dot(w, w)))
            else:
                X = np.fft.fft(z * win)
                p = X.real * X.real + X.imag * X.imag
            wf[r] += p
            if mid.rec is not None:
                mid.rec.feed(z, rate, tuned, None if not short or keep.all()
                             else _soft_mask(keep, short))
            if short:
                Y = np.fft.fft(fs[keep] * swin, axis=1)
                q = (Y.real * Y.real + Y.imag * Y.imag).mean(axis=0)
                srows[r] += q
                # the live view shows what the hydrogen rows are made of: pulses blanked
                live.ring.feed(q, rate, tuned, n_chan / rate, swsum)
            else:
                live.ring.feed(p, rate, tuned, norm=wsum)
    if short:
        gated["rows"] = np.fft.fftshift(srows / fpr, axes=1).astype(np.float32)
        gated["kept"] = kept
    err = src.finish()
    if "overrun" in err.lower():
        log("WARNING: SDR overrun during capture: " + err.strip()[-80:])
    return np.fft.fftshift(wf, axes=1), rate / n_chan, row_s


def _soft_mask(keep, n, edge=0.125):
    """1 on the kept short frames of n samples, 0 on the others, with a raised cosine
    inside each kept frame that borders a silenced one: a hard edge would spread every
    carrier across the band."""
    m = np.repeat(keep.astype(np.float32), n).reshape(-1, n)
    k = max(1, int(n * edge))
    ramp = (0.5 - 0.5 * np.cos(np.pi * (np.arange(k) + 0.5) / k)).astype(np.float32)
    first = np.zeros(len(keep), bool)
    last = np.zeros(len(keep), bool)
    first[1:] = keep[1:] & ~keep[:-1]
    last[:-1] = keep[:-1] & ~keep[1:]
    m[first, :k] *= ramp
    m[last, -k:] *= ramp[::-1]
    return m.ravel()


PEEK_MAX_S = 900.0


class Peek:
    """The receiver between two blocks. While a block is searched nothing is recorded and
    the receiver is free. When a live view is open on the node it is run for that view:
    short spectra into the live rows, nothing kept, and it is off again before the next
    block starts. With no view open nothing here touches the receiver."""

    def __init__(self, src):
        self.src = src
        self.thread = None
        self.halt = threading.Event()
        self.on = False

    def begin(self, gated=None, settle_s=0.0):
        self.end()
        if getattr(self.src, "stopped", False):
            return
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(gated, settle_s, self.halt),
                                       daemon=True)
        self.thread.start()

    def end(self):
        """Back to the caller only when the receiver is free again."""
        t, self.thread = self.thread, None
        if t is None:
            return
        self.halt.set()
        if self.on:
            self.src.kill()             # ends the tool, and with it the read in _run
        t.join(20)
        if self.on:
            self.src.kill()
            self.on = False

    def _run(self, gated, settle_s, halt):
        while not live.ring.watched() and mid.rec is None:
            if halt.wait(0.5):
                return
        src = self.src
        rate = src.rate
        chans = int(gated["chans"]) if gated else live.CHANS
        pick = gated["pick"] if gated else None
        frame = chans * max(1, int(round(rate * 0.2 / chans)))
        win = np.hanning(chans).astype(np.float32)
        wsum = float(np.dot(win, win))
        tuned = float(getattr(src, "center_hz", 0.0))
        mine = None
        try:
            self.on = True
            if halt.is_set():
                return
            src.start(int(rate * PEEK_MAX_S) // frame * frame, frame)
            mine = src.proc
            if halt.is_set():
                return
            live.ring.begin()
            if mid.rec is not None:
                mid.rec.drop()
            skip = int(settle_s * rate // frame) + 1
            for fr in src.frames(frame):
                if halt.is_set():
                    break
                if skip:
                    skip -= 1
                    continue
                fs = src.samples(fr).reshape(-1, chans)
                keep = pick(fs) if pick is not None else None
                if mid.rec is not None:
                    mid.rec.feed(fs.reshape(-1), rate, tuned, None if keep is None or keep.all()
                                 else _soft_mask(keep, chans))
                if keep is not None:
                    fs = fs[keep]
                Y = np.fft.fft(fs * win, axis=1)
                live.ring.feed((Y.real * Y.real + Y.imag * Y.imag).mean(axis=0), rate, tuned,
                               frame / rate, wsum)
        except Exception:               # the live view is an extra: observing goes on
            pass
        finally:
            if src.proc is mine:        # not a capture started after this one was given up
                src.kill()


def input_rms(z):
    """Noise per I/Q component, in the SDR's own counts."""
    return float(np.sqrt(np.mean(z.real * z.real + z.imag * z.imag) / 2))


WEAK_INPUT_COUNTS = 3.0
WEAK_INPUT_TEXT = ("input very weak ({:.1f} counts of noise): the SDR is hearing little more "
                   "than itself. Check the LNA is connected and powered (bias tee on, or its "
                   "own supply) and the cable is good. Line and SETI results will be poor.")


def normalize(wf, prev_ref=None):
    """Divide every channel by its reference level so anything fixed in frequency
    (passband shape, internal combs, steady carriers) divides to 1 while a drifting
    signal, which visits a channel for a few rows only, survives. The reference is the
    geometric mean of this block's per-channel median and the previous block's: a
    burst that fills half of one block (the Wow! event lasted 72 s) then lifts only a
    quarter of the reference and is still found, while a carrier that flickers or
    changes level between blocks still divides to about 1. Returns this block's
    median for the next call."""
    med = np.median(wf, axis=0)
    ref = med if prev_ref is None or prev_ref.shape != med.shape else np.sqrt(med * prev_ref)
    wf /= (ref + 1e-9)
    return med


def blank_set(n_chan, chan_bw, dc_notch_hz, exclude_if_khz):
    dcn = int(dc_notch_hz / chan_bw)
    blank = set(range(n_chan // 2 - dcn, n_chan // 2 + dcn + 1))
    for lo_khz, hi_khz in exclude_if_khz or []:
        a = n_chan // 2 + int(lo_khz * 1e3 / chan_bw)
        b = n_chan // 2 + int(hi_khz * 1e3 / chan_bw)
        blank |= set(range(max(0, a), min(n_chan, b + 1)))
    return {c for c in blank if 0 <= c < n_chan}


def _shift_add(acc, row, s):
    n = row.size
    if s == 0:
        acc += row
    elif s > 0:
        acc[:n - s] += row[s:]
    else:
        acc[-s:] += row[:n + s]


def drift_search(wf, chan_bw, row_s, max_drift, snr_thresh, blank_chans=(),
                 edge_frac=0.10, max_trials=801, log=print, cancel=None):
    """Try every integer channel shift across the block, sum along each drift
    line, flag channels above snr_thresh (MAD based). Each hit carries its
    width in Hz and its coverage (how many rows the track really occupies)."""
    rows, nch = wf.shape
    lo, hi = int(nch * edge_frac), int(nch * (1 - edge_frac))
    total_s = max(rows - 1, 1) * row_s
    m = int(np.floor(max_drift * total_s / chan_bw))
    if m < 1:
        log(f"WARNING: drift unmeasurable (chan_bw {chan_bw:.2f} Hz, T {total_s:.0f} s)")
        m = 0
    if 2 * m + 1 > max_trials:
        m = (max_trials - 1) // 2
    blank = np.array(sorted(c for c in blank_chans if lo <= c < hi), dtype=int)
    keep = np.ones(hi - lo, dtype=bool)
    if blank.size:
        keep[blank - lo] = False
    ridx = np.arange(rows)
    hits = {}
    clip = None
    for dch in range(-m, m + 1):
        if cancel is not None and cancel():
            return []                     # stopping: the block is abandoned anyway
        shifts = np.round(ridx * (dch / max(rows - 1, 1))).astype(int)
        acc = np.zeros(nch, dtype=np.float32)
        for s in np.unique(shifts):
            _shift_add(acc, wf[shifts == s].sum(axis=0), int(s))
        seg = acc[lo:hi].copy()
        if blank.size:
            seg[blank - lo] = np.median(seg)
        if clip is None:
            # one ceiling per block: noise sums have the same spread at every drift,
            # and a signal must not raise its own baseline (or its neighbours')
            g0 = seg[keep] if blank.size else seg
            m0 = np.median(g0)
            clip = m0 + 5.0 * 1.4826 * np.median(np.abs(g0 - m0))
        base = uniform_filter1d(np.minimum(seg, clip), 301, mode="nearest")
        norm = seg / (base + 1e-9)
        if blank.size:
            norm[blank - lo] = 1.0
        good = norm[keep] if blank.size else norm
        if good.size < 100:
            continue
        med = np.median(good)
        mad = np.median(np.abs(good - med)) * 1.4826 + 1e-9
        snr = (norm - med) / mad
        drift = dch * chan_bw / total_s
        above = snr > snr_thresh
        e = np.diff(np.concatenate(([0], above.astype(np.int8), [0])))
        starts = np.flatnonzero(e == 1)
        ends = np.flatnonzero(e == -1)
        for c in np.flatnonzero(above):
            ch = c + lo
            if hits.get(ch, {"snr": -1})["snr"] < snr[c]:
                k = np.searchsorted(starts, c, side="right") - 1
                hits[ch] = {"chan": int(ch), "drift_hz_s": float(drift),
                            "snr": float(snr[c]),
                            "width_hz": float((ends[k] - starts[k]) * chan_bw)}
    out = []
    for ch in sorted(hits):
        h = hits[ch]
        if out and ch - out[-1]["chan"] <= 3:
            if h["snr"] > out[-1]["snr"]:
                out[-1] = h
        else:
            out.append(h)
    out = drop_ghosts(out, chan_bw, total_s)
    floor = float(np.median(wf))
    for h in out:
        dch = int(round(h["drift_hz_s"] * total_s / chan_bw))
        sh = np.round(ridx * (dch / max(rows - 1, 1))).astype(int)
        track = wf[ridx, np.clip(h["chan"] + sh, 0, nch - 1)]
        x = np.clip(track - floor, 0.0, None)
        h["coverage"] = float((x.sum() ** 2) / (np.sum(x * x) + 1e-12)) if x.sum() > 0 else 0.0
        # a line at the same level in every row of the block is a carrier whose level
        # changed since the reference block, not a burst and not a drifter
        h["flat"] = bool(dch == 0 and h["coverage"] >= FLAT_COVERAGE * rows
                         and x.mean() > 0 and x.std() < FLAT_RMS * x.mean())
    return out


GHOST_RATIO = 3.0
FLAT_COVERAGE = 0.85   # of the rows
FLAT_RMS = 0.15        # row to row scatter, as a fraction of the level


def drop_ghosts(hits, chan_bw, total_s, near_ch=2):
    """Any drift line that crosses a strong track collects a row or two of it, so a
    strong signal reports weak copies at other drifts up to twice the drift reach
    away. A hit whose track meets a much stronger hit's track inside the block is
    that crossing. Two real signals of similar strength that cross are both kept."""
    if len(hits) < 2:
        return hits
    span = [(h["chan"], h["drift_hz_s"] * total_s / chan_bw) for h in hits]
    order = sorted(range(len(hits)), key=lambda i: -hits[i]["snr"])
    keep = []
    for i in order:
        c, d = span[i]
        ghost = False
        for j in keep:
            if hits[j]["snr"] < GHOST_RATIO * hits[i]["snr"]:
                continue
            a = c - span[j][0]                 # separation at the first row
            b = a + d - span[j][1]             # and at the last
            if min(abs(a), abs(b)) <= near_ch or a * b < 0:
                ghost = True
                break
        if not ghost:
            keep.append(i)
    return [hits[i] for i in sorted(keep)]


def cluster_hits(hits, gap=200):
    """Collapse hits within `gap` channels into one (keep the peak)."""
    if not hits:
        return []
    hits = sorted(hits, key=lambda h: h["chan"])
    out = [hits[0]]
    for h in hits[1:]:
        if h["chan"] - out[-1]["chan"] <= gap:
            if h["snr"] > out[-1]["snr"]:
                out[-1] = h
        else:
            out.append(h)
    return out


def sky_freq(center_hz, n_chan, chan_bw, chan):
    return center_hz + (chan - n_chan / 2) * chan_bw
