# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""Everything that touches disk: state dir layout, hit CSVs, status.json,
footprint caps. The caps make it impossible for the survey to fill a card."""
import calendar
import contextlib
import glob
import json
import os
import shutil
import time

import numpy as np


def replace(src, dst, tries=10):
    """os.replace that tolerates a reader holding dst open on Windows."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.2)


def pack_full(wf):
    """A waterfall at half the size, for save_full(): log10 of the power over the block's
    median, as float16. The step is under 0.3 % of the power within a factor 10 of the
    median, far below the noise of one cell."""
    scale = float(np.median(wf[0])) or 1.0
    out = np.empty(wf.shape, np.float16)
    tiny = scale * 1e-30
    with np.errstate(over="ignore"):
        for i in range(wf.shape[0]):                  # row by row: no second full-size copy
            out[i] = np.log10(np.maximum(wf[i], tiny) / scale)
    return out, scale


def load_full(path):
    """(waterfall as the search first saw it, float32, and its details) from a save_full()
    file. The waterfall is before normalize() and before any channel was blanked."""
    with np.load(path, allow_pickle=False) as z:
        meta = {k: z[k].item() for k in z.files if k not in ("log10_power", "scale")}
        wf = np.power(np.float32(10.0), z["log10_power"].astype(np.float32))
        wf *= np.float32(z["scale"].item())
    return wf, meta


def stamp_time(name):
    """Unix time of a block from its UTC stamp, 20261126T144211Z, or None."""
    try:
        return calendar.timegm(time.strptime(os.path.basename(name)[:16], "%Y%m%dT%H%M%SZ"))
    except ValueError:
        return None


def full_block_bytes(rows, n_chan):
    """Size on disk of one save_full() block."""
    return int(rows) * int(n_chan) * 2 + 2048


def blocks_per_day(blocks_csv):
    """Search blocks a day as this node has been making them, from the last day of its
    block table. None when there is too little to tell."""
    try:
        with open(blocks_csv, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 262144))
            lines = f.read().decode("ascii", "replace").splitlines()
    except OSError:
        return None
    ts = sorted(t for t in (stamp_time(ln) for ln in lines) if t)
    if not ts:
        return None
    ts = [t for t in ts if t > ts[-1] - 86400.0]
    span = ts[-1] - ts[0]
    if len(ts) < 20 or span < 3 * 3600:
        return None
    return (len(ts) - 1) / span * 86400.0


def end_row(path):
    """A table whose last row was cut short by a crash or power cut: that row is ended
    here, so the next row written is not joined to it and lost."""
    try:
        with open(path, "r+b") as f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.seek(0, os.SEEK_END)
                    f.write(b"\n")
    except OSError:
        pass


def _by_age(paths):
    """Oldest first. A file deleted between the glob and the stat is skipped."""
    aged = []
    for p in paths:
        with contextlib.suppress(OSError):
            aged.append((os.path.getmtime(p), p))
    return [p for _, p in sorted(aged)]


class Store:
    def __init__(self, state_dir):
        self.dir = state_dir
        self.hits = os.path.join(state_dir, "hits.csv")
        self.rfi = os.path.join(state_dir, "rfi.csv")
        self.status = os.path.join(state_dir, "status.json")
        self.totals = os.path.join(state_dir, "totals.json")
        self.log_path = os.path.join(state_dir, "survey.log")
        self._stdout_ok = True
        self.wf_dir = os.path.join(state_dir, "waterfalls")
        self.snip_dir = os.path.join(state_dir, "snippets")
        self.raw_dir = os.path.join(state_dir, "raw")
        self.full_dir = os.path.join(state_dir, "full")
        self.latest = os.path.join(state_dir, "latest.png")
        self.latest_npz = os.path.join(state_dir, "latest.npz")
        self.blocks = os.path.join(state_dir, "blocks.csv")
        self.spur_path = os.path.join(state_dir, "spur_mask.json")
        for d in (state_dir, self.wf_dir, self.snip_dir):
            os.makedirs(d, exist_ok=True)

    def log(self, msg):
        line = "{}  {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        if self._stdout_ok:
            try:
                print(line, flush=True)
            except (OSError, ValueError):
                # the desktop app that was reading this pipe is gone: observing goes on,
                # survey.log keeps the record (Windows raises EINVAL, not EPIPE)
                self._stdout_ok = False
        try:
            if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > 5_000_000:
                replace(self.log_path, self.log_path + ".1")
            with open(self.log_path, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass

    @staticmethod
    def atomic_json(path, obj):
        def d(o):
            if isinstance(o, np.integer):
                return int(o)
            if isinstance(o, np.floating):
                return float(o)
            return str(o)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(obj, f, default=d)
            f.flush()
            os.fsync(f.fileno())        # survive a power cut: never a zero-length file
        replace(tmp, path)

    def read_json(self, path, default):
        try:
            return json.load(open(path))
        except Exception:
            return default

    def append_hits(self, hits, block, path):
        # a power cut can leave the file created but empty: it still needs its header
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        end_row(path)
        with open(path, "a") as f:
            if new:
                f.write("utc,local,sky_freq_hz,drift_hz_s,snr,width_hz,coverage,thumb,sdr\n")
            for h in hits:
                sky = block["center_hz"] + (h["chan"] - block["n_chan"] / 2) * block["chan_bw"]
                f.write("{},{},{:.0f},{:.4f},{:.2f},{:.1f},{:.1f},{},{}\n".format(
                    block["utc"], block["local"], sky, h["drift_hz_s"], h["snr"],
                    h.get("width_hz", 0), h.get("coverage", -1), block["thumb"],
                    block.get("sdr", "")))

    def append_block(self, block, n_cands, n_carriers, top_snr):
        """One row per block so the app can list them like hydrogen-line scans.
        Bounded to the last 2000 rows (about 150 KB), same as scans.csv."""
        new = not os.path.exists(self.blocks) or os.path.getsize(self.blocks) == 0
        end_row(self.blocks)
        with open(self.blocks, "a") as f:
            if new:
                f.write("utc,local,thumb,hits,carriers,top_snr,center_hz\n")
            f.write("{},{},{},{},{},{:.1f},{:.0f}\n".format(
                block["utc"], block["local"], block["thumb"], n_cands, n_carriers,
                top_snr, block["center_hz"]))
        try:
            if os.path.getsize(self.blocks) > 200_000:
                with open(self.blocks, "rb") as f:      # bytes: a damaged row cannot stop it
                    lines = f.readlines()
                with open(self.blocks + ".tmp", "wb") as f:
                    f.writelines(lines[:1] + lines[-2000:])
                replace(self.blocks + ".tmp", self.blocks)
        except OSError:
            pass

    def count_hits(self):
        try:
            with open(self.hits, "rb") as f:
                return max(0, sum(1 for _ in f) - 1)
        except OSError:
            return 0

    def footprint_bytes(self):
        b = 0
        for pat in ("*.csv", "*.png", "*.json", "*.log", "waterfalls/*.png", "snippets/*.npz",
                    "hline/*"):
            for f in glob.glob(os.path.join(self.dir, pat)):
                with contextlib.suppress(OSError):
                    b += os.path.getsize(f)
        return b

    def free_bytes(self):
        try:
            return shutil.disk_usage(self.dir).free
        except OSError:
            return 1 << 40

    def can_write(self, adv):
        return self.free_bytes() > float(adv["critical_free_gb"]) * 1e9

    def save_full(self, packed, meta, adv, days=10):
        """One block's whole waterfall, as pack_full() made it, under full/. Blocks older
        than `days` go, and the oldest go sooner when the drive runs short. Returns the path."""
        logp, scale = packed
        floor = float(adv["free_floor_gb"]) * 1e9
        if self.free_bytes() < logp.nbytes + floor:
            raise OSError("%.1f GB free, too little" % (self.free_bytes() / 1e9))
        os.makedirs(self.full_dir, exist_ok=True)
        path = os.path.join(self.full_dir, meta["utc"] + ".npz")
        np.savez(path + ".tmp.npz", log10_power=logp, scale=scale, **meta)
        replace(path + ".tmp.npz", path)
        now = stamp_time(path) or time.time()
        cut = now - max(float(days), 0.0) * 86400.0
        aged = []
        for f in glob.glob(os.path.join(self.full_dir, "*.npz")):
            if os.path.abspath(f) == os.path.abspath(path) or f.endswith(".tmp.npz"):
                continue                                  # never the one just written
            t = stamp_time(f)
            if t is None:
                with contextlib.suppress(OSError):
                    t = os.path.getmtime(f)
            if t is not None:
                aged.append((t, f))
        for t, f in sorted(aged):
            if t >= cut and self.free_bytes() >= floor:
                break
            with contextlib.suppress(OSError):
                os.remove(f)
        return path

    def _rotatable(self):
        return _by_age(glob.glob(os.path.join(self.snip_dir, "*.npz")) +
                       glob.glob(os.path.join(self.wf_dir, "*.png")) +
                       glob.glob(os.path.join(self.dir, "hline", "obs_*")))

    def enforce_caps(self, adv):
        cap = float(adv["footprint_cap_gb"]) * 1e9
        free_floor = float(adv["free_floor_gb"]) * 1e9
        for d, pat, keep in ((self.wf_dir, "*.png", adv["keep_waterfalls"]),
                             (self.snip_dir, "*.npz", adv["keep_snippets"])):
            files = _by_age(glob.glob(os.path.join(d, pat)))
            for f in files[:max(0, len(files) - keep)]:
                with contextlib.suppress(OSError):
                    os.remove(f)
        csv_cap = int(float(adv["csv_cap_mb"]) * 1e6)
        keep_rows = int(adv["csv_keep_rows"])
        for p in (self.hits, self.rfi):
            try:
                if os.path.exists(p) and os.path.getsize(p) > csv_cap:
                    with open(p, "rb") as f:
                        lines = f.readlines()
                    with open(p + ".tmp", "wb") as f:
                        f.writelines(lines[:1] + lines[-keep_rows:])
                    replace(p + ".tmp", p)
            except OSError:
                pass
        used = self.footprint_bytes()
        if used <= cap and self.free_bytes() >= free_floor:
            return
        for f in self._rotatable():
            if used <= cap and self.free_bytes() >= free_floor:
                break
            try:
                size = os.path.getsize(f)
                os.remove(f)
                used -= size
            except OSError:
                continue
