# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
"""A continuous record for short signals: one spectrum a second at 65536 channels, pulses
silenced, also while a block is being searched. A signal of a few seconds is thinned out in
a block's long rows, or falls between two blocks altogether.

Off unless advanced.mid_record is set. Files hold up to 300 rows each under mid/, as tenths
of a dB over the row's own median in one byte, and the oldest go when they pass the limit."""
import contextlib
import glob
import os
import queue
import threading
import time

import numpy as np
from scipy import fft as sfft

CHANS = 65536
ROWS = 300
ZERO = 60                     # the byte that means the row's median: -6.0 to +19.5 dB

rec = None                    # the running Recorder, None when the record is off


def unpack(db):
    """Power over the row's median from the bytes of a file."""
    return np.power(np.float32(10.0), (db.astype(np.float32) - ZERO) / 100.0)


class Recorder:
    def __init__(self, folder, keep_gb=40.0, log=print):
        self.folder, self.keep, self.log = folder, float(keep_gb) * 1e9, log
        os.makedirs(folder, exist_ok=True)
        self.win = np.hanning(CHANS).astype(np.float32)
        self.lock = threading.Lock()
        self.q = queue.Queue(maxsize=3)
        self.work = queue.Queue(maxsize=12)     # about two seconds of samples
        self.skipped = 0
        self.warned = False
        self._new()
        threading.Thread(target=self._write, daemon=True).start()
        threading.Thread(target=self._run, daemon=True).start()

    def _new(self):
        self.rows, self.key = [], None
        self._clear()

    def drop(self):
        """A new capture starts: a part filled second is not a row."""
        self._put(None)

    def _put(self, item):
        """Never waits: a computer that cannot keep up loses seconds of this record, not
        samples of the search."""
        try:
            self.work.put_nowait(item)
        except queue.Full:
            self.skipped += 1

    def _clear(self):
        self.acc, self.acc_w, self.acc_s = None, 0.0, 0.0

    def feed(self, z, rate, center_hz, mask=None):
        """Samples as they come in. mask: 0 to 1 for each sample, None when all are good."""
        self._put((z, float(rate), float(center_hz), mask, time.time()))

    def _run(self):
        while True:
            item = self.work.get()
            try:
                if item is None:
                    self._clear()
                else:
                    self._add(*item)
            except Exception as e:
                if not self.warned:
                    self.warned = True
                    self.log(f"short signal record: {e}")
            self.work.task_done()

    def _add(self, z, rate, center_hz, mask, now):
        n = z.size // CHANS
        if not n:
            return
        z = z[:n * CHANS].reshape(n, CHANS)
        w = np.broadcast_to(self.win, z.shape) if mask is None else (
            self.win * mask[:n * CHANS].reshape(n, CHANS))
        X = sfft.fft((z * w).astype(np.complex64), axis=1, overwrite_x=True)
        p = (X.real * X.real + X.imag * X.imag).sum(axis=0)
        with self.lock:
            key = (round(float(center_hz)), round(float(rate)))
            if self.key is not None and key != self.key:
                self._flush()
            self.key = key
            self.acc = p if self.acc is None else self.acc + p
            self.acc_w += float((w * w).sum())
            self.acc_s += n * CHANS / float(rate)
            if self.acc_s < 1.0:
                return
            if self.acc_w > 0:
                p = np.fft.fftshift(self.acc) / self.acc_w
                med = float(np.median(p)) or 1.0
                db = np.rint(100.0 * np.log10(np.maximum(p / med, 1e-3))) + ZERO
                self.rows.append((now, self.acc_s, med,
                                  np.clip(db, 0, 255).astype(np.uint8)))
            self._clear()
            if len(self.rows) >= ROWS:
                self._flush()

    def _flush(self):
        if self.rows:
            with contextlib.suppress(queue.Full):   # a disk that cannot keep up: observing goes on
                self.q.put_nowait((self.key, self.rows))
        self.rows = []
        self._clear()

    def close(self):
        self.work.join()
        with self.lock:
            self._flush()

    def _write(self):
        while True:
            (center, rate), rows = self.q.get()
            try:
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(rows[0][0]))
                path = os.path.join(self.folder, stamp + ".npz")
                np.savez(path + ".tmp.npz", t=np.array([r[0] for r in rows]),
                         dt=np.array([r[1] for r in rows], np.float32),
                         median=np.array([r[2] for r in rows]),
                         db=np.stack([r[3] for r in rows]), center_hz=center, rate=rate)
                os.replace(path + ".tmp.npz", path)
                self._prune()
            except Exception as e:          # the record is an extra: never stop the search
                if not self.warned:
                    self.warned = True
                    self.log(f"short signal record: {e}")

    def _prune(self):
        files = sorted(glob.glob(os.path.join(self.folder, "2*Z.npz")))
        sizes = [os.path.getsize(f) for f in files]
        total = sum(sizes)
        for f, s in zip(files, sizes, strict=True):
            if total <= self.keep:
                break
            os.remove(f)
            total -= s
