# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""Binocular mode: the capture in progress, one coarse spectrum a second.

The observer hands in each row as it makes it. The rows sit in a short ring in memory,
never on disk, and the node's API sends the ones newer than a time; the app asks while
its Binocular tab is open. Nothing here changes what is recorded."""
import calendar
import collections
import csv
import glob
import os
import threading
import time

import numpy as np

CHANS = 1024
KEEP = 600                 # rows held: ten minutes
SEND = 190                 # rows in one answer at most: a view that opens gets three
                           # minutes at once (about 780 KB)
SIG, REF, REF_MEAN = 0, 1, 2
# f0 is the sky frequency of the middle of the first channel, df the channel width;
# dt the seconds of signal in the row. REF rows are the frequency switched reference
# as it comes in, REF_MEAN the average of the last whole reference phase.
ROW = np.dtype([("t", "<f8"), ("f0", "<f8"), ("df", "<f8"), ("dt", "<f4"),
                ("kind", "<i4"), ("spec", "<f4", (CHANS,))])


def fit(spec):
    """A spectrum of any length as CHANS channels over the same band."""
    spec = np.asarray(spec, np.float32).ravel()
    n = spec.size
    if n == CHANS:
        return spec
    if n > CHANS and n % CHANS == 0:
        return spec.reshape(CHANS, n // CHANS).mean(axis=1)
    x = (np.arange(CHANS) + 0.5) * n / CHANS - 0.5
    return np.interp(x, np.arange(n), spec).astype(np.float32)


class Ring:
    def __init__(self, keep=KEEP):
        self.lock = threading.Lock()
        self.rows = collections.deque(maxlen=keep)
        self.ref = None                # the REF_MEAN row
        self.kind = SIG
        self.skip = 0
        self.asked = 0.0               # when a live view last asked for rows
        self._ref_sum, self._ref_n, self._ref_dt = None, 0, 0.0
        self.begin()

    def watched(self, within_s=10.0):
        """Is a live view open on this node right now?"""
        return time.time() - self.asked < within_s

    def seed(self, folder):
        """A node that starts again has no reference until it takes the next one. The
        last one it saved (obs_*_ref.dat in its hydrogen folder) has the same band
        shape, so the view is flat from the first row."""
        try:
            path = sorted(glob.glob(os.path.join(folder, "obs_*_ref.dat")))[-1]
            with open(path[:-4] + ".header") as f:
                hdr = dict(ln.strip().split("=", 1) for ln in f if "=" in ln)
            n, band = int(float(hdr["channels"])), float(hdr["bandwidth"])
            rows = np.fromfile(path, np.float32)
            rows = rows[:rows.size // n * n].reshape(-1, n)
            spec = rows.mean(axis=0, dtype=np.float64)
            if not rows.size or not np.isfinite(spec).all() or band <= 0:
                return
            row = np.zeros(1, ROW)
            row["t"], row["kind"] = os.path.getmtime(path), REF_MEAN
            row["df"] = band / CHANS
            row["f0"] = float(hdr["frequency"]) - band / 2.0 + (n / CHANS - 1) / 2.0 * band / n
            row["dt"] = rows.shape[0] * float(hdr.get("t_sample", 1.0))
            row["spec"] = fit(spec)
        except (IndexError, OSError, ValueError, KeyError):
            return
        with self.lock:
            if self.ref is None:
                self.ref = row

    def begin(self):
        """A new capture starts: a part filled second of the last one is dropped."""
        self._acc, self._acc_s, self._acc_n = None, 0.0, 0

    def phase(self, ref):
        """The receiver was retuned, onto the reference or back onto the signal. The
        first row after it can hold the tuner settling and is dropped."""
        with self.lock:
            if self.kind == REF and self._ref_n:
                row = np.zeros(1, ROW)
                row["t"], row["kind"] = time.time(), REF_MEAN
                row["f0"], row["df"] = self._ref_at
                row["dt"] = self._ref_dt
                row["spec"] = self._ref_sum / self._ref_n
                self.ref = row
            self.kind = REF if ref else SIG
            self.skip = 1
            self._ref_sum, self._ref_n, self._ref_dt = None, 0, 0.0
        self.begin()

    def push(self, spec, center_hz, band_hz, dt):
        """One row, lowest frequency first, band_hz wide around center_hz."""
        if self.skip:
            self.skip -= 1
            return
        n = np.size(spec)
        chw = band_hz / n
        row = np.zeros(1, ROW)
        row["t"], row["dt"], row["kind"] = time.time(), dt, self.kind
        row["df"] = band_hz / CHANS
        row["f0"] = center_hz - band_hz / 2.0 + (n / CHANS - 1) / 2.0 * chw
        row["spec"] = fit(spec)
        with self.lock:
            self.rows.append(row)
            if self.kind == REF:
                s = row["spec"][0].astype(np.float64)
                self._ref_sum = s if self._ref_sum is None else self._ref_sum + s
                self._ref_n += 1
                self._ref_dt += float(dt)
                self._ref_at = (float(row["f0"][0]), float(row["df"][0]))

    def feed(self, power, rate, center_hz, seconds=None, norm=1.0):
        """One frame's power from the search, in FFT order (not shifted): its long
        transform, or a shorter spectrum of the same samples with `seconds` the time
        they span. `norm` is the sum of the squared window of that transform: with it
        every row is in the same unit whatever the transform's length, so rows made
        in different ways can sit in one picture. Frames are gathered until a second
        of them is in, then go out as one row."""
        n = power.size
        m = n // CHANS
        if n >= CHANS and n % CHANS == 0:
            # the fine channels around each coarse one, so the row sits on the same
            # frequencies as a transform of CHANS points (to half a fine channel)
            p = power if m == 1 else np.roll(power, m // 2)
            p = np.fft.fftshift(p.reshape(CHANS, m).sum(axis=1, dtype=np.float64))
        else:
            p, m = np.fft.fftshift(power).astype(np.float64), 1
        if self._acc is None or self._acc.size != p.size:
            self._acc, self._acc_s, self._acc_n = np.zeros(p.size), 0.0, 0
        self._acc += p
        self._acc_n += 1
        self._acc_s += n / float(rate) if seconds is None else float(seconds)
        if self._acc_s >= 1.0:
            spec = self._acc / (self._acc_n * m * float(norm))
            dt = self._acc_s
            self.begin()
            self.push(spec, center_hz, rate, dt)

    def since(self, after, limit=SEND):
        """The rows newer than a time as bytes, the reference average first."""
        self.asked = time.time()
        with self.lock:
            out = [r for r in self.rows if r["t"][0] > after][-int(limit):]
            if self.ref is not None and self.ref["t"][0] > after:
                out.insert(0, self.ref)
        return np.concatenate(out).tobytes() if out else b""


ring = Ring()


def rows_from(body):
    """The rows in an answer of since()."""
    return np.frombuffer(body[:len(body) // ROW.itemsize * ROW.itemsize], ROW).copy()


# What the search found: when its block began, where, its drift and how strong.
HIT = np.dtype([("t", "<f8"), ("mhz", "<f8"), ("drift", "<f4"), ("snr", "<f4")])
MARK_S = 1800.0            # a find is marked on the live view this long


def hits_from(body):
    """The finds in an answer of the node's /live/hits (rows of hits.csv)."""
    out = []
    for r in csv.DictReader(body.decode("utf-8", "replace").splitlines()):
        try:
            t = calendar.timegm(time.strptime(r["utc"], "%Y%m%dT%H%M%SZ"))
            out.append((t, float(r["sky_freq_hz"]) / 1e6, float(r["drift_hz_s"]), float(r["snr"])))
        except (KeyError, TypeError, ValueError):
            continue
    return np.array(out, HIT)


def marks(hits, x, now=None):
    """The finds to mark on a spectrum whose channels are at x MHz: those of the last
    MARK_S seconds that fall on it, one for a channel (its newest, then its strongest),
    as (channel, find) pairs in order of frequency."""
    now = time.time() if now is None else now
    if not len(hits) or len(x) < 2:
        return []
    dx = x[1] - x[0]
    best = {}
    for h in hits[hits["t"] > now - MARK_S]:
        c = int(round((h["mhz"] - x[0]) / dx))
        if not 0 <= c < len(x):
            continue
        if c not in best or (h["t"], h["snr"]) > (best[c]["t"], best[c]["snr"]):
            best[c] = h
    return sorted(best.items())


TINY = 1e-30
NEAR_S = 0.8               # a waterfall second takes the row this near to it, or stays empty
SLOW_S = 3.0               # rows up to this far apart are one capture: no empty second between


def _median(y, n):
    """Running median over n channels, the ends held."""
    pad = np.pad(y, n // 2, mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(pad, n), axis=1)


def _level(y, keep, n):
    """Running median over n channels of the kept ones alone; where none is kept in
    reach, the level of the nearest place that has one."""
    pad = np.pad(np.where(keep, y, np.nan), n // 2, constant_values=np.nan)
    win = np.sort(np.lib.stride_tricks.sliding_window_view(pad, n), axis=1)   # nan last
    have = np.isfinite(win).sum(axis=1)
    at = np.arange(len(y))
    lo = win[at, np.maximum(have - 1, 0) // 2]
    out = 0.5 * (lo + win[at, np.maximum(have, 1) // 2])
    ok = have > 0
    if ok.any() and not ok.all():
        out[~ok] = np.interp(at[~ok], at[ok], out[ok])
    return out


class Scope:
    """What the app holds of a node's rows, and the three pictures made of them."""

    def __init__(self, span_s=300):
        self.span = int(span_s)
        self.clear()
        self.last = 0.0                # the newest row time seen: asked for after it

    def clear(self):
        self.sig = np.zeros(0, ROW)
        self.ref = None
        self.kind = SIG

    def add(self, rows):
        """Take an answer's rows. True when the pictures changed."""
        rows = rows[rows["t"] > self.last]
        if not rows.size:
            return False
        self.last = float(rows["t"].max())
        changed = False
        for r in rows[rows["kind"] == REF_MEAN]:
            self.ref = r.copy()
            changed = True
        sig = rows[rows["kind"] == SIG]
        if sig.size:
            at = (sig["f0"][-1], sig["df"][-1])
            sig = sig[(sig["f0"] == at[0]) & (sig["df"] == at[1])]
            if self.sig.size and (self.sig["f0"][-1], self.sig["df"][-1]) != at:
                self.sig = np.zeros(0, ROW)        # retuned: the old rows are another band
                if self.ref is not None and self.ref["t"] < sig["t"][0]:
                    self.ref = None
            self.sig = np.concatenate([self.sig, sig])
            self.sig = self.sig[self.sig["t"] > self.sig["t"][-1] - self.span - 5]
            changed = True
        live = rows[rows["kind"] != REF_MEAN]
        if live.size and int(live["kind"][-1]) != self.kind:
            self.kind = int(live["kind"][-1])
            changed = True
        return changed

    def _ref(self):
        """The reference to divide by, when it was taken at this sample rate."""
        if self.ref is not None and self.sig.size and self.ref["df"] == self.sig["df"][-1]:
            return np.maximum(self.ref["spec"].astype(np.float64), TINY)
        return None

    def _flat(self):
        """The reference with what only it holds taken out. A carrier in the reference
        tuning alone is not in the signal, so signal over reference dips there: a narrow
        dip, which nothing on the sky makes. Where the held rows over the reference
        stand far below their neighbours (the rule the hydrogen plot clips spurs by),
        the reference is brought down to them, to the level of the channels beside that
        are not in a dip (a line with side lines would pull a plain median down, and
        leave a shallow hollow). What stands above is left alone."""
        ref = self._ref()
        if ref is None:
            return None
        xs = self.sig["spec"].mean(axis=0, dtype=np.float64) / ref
        xs = xs / np.median(xs)
        d = xs - _median(xs, 9)
        mid = d[CHANS // 8:-CHANS // 8]
        mad = np.median(np.abs(mid - np.median(mid))) * 1.4826 + 1e-12
        wide = _median(xs, 31)
        dip = (d < -6.0 * mad) & (np.abs(d) > 0.5 * np.abs(xs - wide))
        dip = np.convolve(dip, np.ones(5), mode="same") > 0
        if not dip.any() or dip.all():
            return ref
        level = _level(xs, ~dip, 31)       # of the channels beside, not of the dips
        dip &= xs < level                  # only ever raised: nothing that stands above is cut
        return np.where(dip, ref * xs / np.maximum(level, TINY), ref)

    def inside(self, down_db=6.0):
        """(first, last + 1) of the channels the receiver's filter passes: the stretch
        around the middle of the band that stays within down_db of the middle's level,
        taken from the reference, or from the held rows when there is none. Beyond it
        the sky is not seen, only what the receiver adds. The ends are rounded outwards
        to eight channels so the noise does not move them."""
        if not self.sig.size:
            return 0, CHANS
        ref = self._ref()
        shape = ref if ref is not None else np.median(self.sig["spec"], axis=0)
        y = 10 * np.log10(np.maximum(np.asarray(shape, np.float64), TINY))
        y = _median(y, 15)
        ok = y > np.median(y[CHANS * 3 // 8:CHANS * 5 // 8]) - down_db
        a = b = CHANS // 2
        if not ok[a]:
            return 0, CHANS
        while a > 0 and ok[a - 1]:
            a -= 1
        while b < CHANS - 1 and ok[b + 1]:
            b += 1
        return a // 8 * 8, min(CHANS, -(-(b + 1) // 8) * 8)

    def mhz(self):
        r = self.sig[-1]
        return (r["f0"] + np.arange(CHANS) * r["df"]) / 1e6

    def recent(self, seconds, gap_s=10.0):
        """The newest rows that together hold `seconds` of signal. Counted in signal, not
        on the clock: a node that lags sends a second of signal every two seconds. It
        does not reach back over a break longer than gap_s (the reference, a stop):
        what came before may be another sky."""
        t, dt = self.sig["t"], self.sig["dt"]
        n, have = 0, 0.0
        for i in range(t.size - 1, -1, -1):
            if n and t[i + 1] - t[i] > gap_s:
                break
            n += 1
            have += float(dt[i])
            if have >= float(seconds) - 0.5:
                break
        return self.sig[t.size - n:]

    def spectrum(self, seconds):
        """dB of the last seconds of signal: over the reference when there is one, else
        as received. The median is taken off, so the baseline sits at 0."""
        if not self.sig.size:
            return None
        rows = self.recent(seconds)
        s = rows["spec"].mean(axis=0, dtype=np.float64)
        ref = self._flat()
        if ref is not None:
            s = s / ref
        y = 10 * np.log10(np.maximum(s, TINY))
        return y - np.median(y)

    def waterfall(self):
        """(span, CHANS) dB, a row for each second, the newest last. Each row has its
        own median taken off: what stands out is narrow, the band power has its own
        trace. Seconds with no signal row (the reference is being taken) are NaN."""
        if not self.sig.size:
            return None
        ref = self._flat()
        if ref is None:
            ref = np.maximum(np.median(self.sig["spec"], axis=0).astype(np.float64), TINY)
        t = self.sig["t"]
        cells = t[-1] - np.arange(self.span - 1, -1, -1.0)
        i = np.clip(np.searchsorted(t, cells), 1, max(1, t.size - 1))
        lo = np.clip(i - 1, 0, t.size - 1)
        i = np.clip(i, 0, t.size - 1)
        slow = t[i] - t[lo] <= SLOW_S          # between two rows of a node that lags
        i = np.where(np.abs(t[lo] - cells) <= np.abs(t[i] - cells), lo, i)
        ok = np.abs(t[i] - cells) <= np.where(slow, SLOW_S / 2, NEAR_S)
        out = np.full((self.span, CHANS), np.nan, np.float32)
        used = np.unique(i[ok])
        db = np.full((t.size, CHANS), np.nan, np.float32)
        d = 10 * np.log10(np.maximum(self.sig["spec"][used] / ref, TINY))
        db[used] = d - np.median(d, axis=1, keepdims=True)
        out[ok] = db[i[ok]]
        return out

    def power(self):
        """(seconds before the newest row, dB over the median) of the band power of each
        signal row: the middle of the band, without the receiver's centre spike. A NaN
        stands where rows are missing, so the trace is not drawn across the gap."""
        if not self.sig.size:
            return None
        keep = np.ones(CHANS, bool)
        keep[:CHANS // 10] = keep[-(CHANS // 10):] = False
        keep[CHANS // 2 - 2:CHANS // 2 + 3] = False
        p = self.sig["spec"][:, keep].mean(axis=1, dtype=np.float64)
        p = np.maximum(p, TINY)
        t, db = self.sig["t"] - self.sig["t"][-1], 10 * np.log10(p / np.median(p))
        gap = np.flatnonzero(np.diff(t) > 3.0) + 1
        return np.insert(t, gap, t[gap] - 1.0), np.insert(db, gap, np.nan)
