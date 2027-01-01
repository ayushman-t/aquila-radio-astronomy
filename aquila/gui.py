# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""Desktop app. Plain native widgets, no theme. Shows what a node is doing,
starts and stops it locally, and reads remote nodes over their API."""
import calendar
import concurrent.futures
import contextlib
import csv
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import numpy as np
from PySide6.QtCore import (
    QEvent,
    QProcess,
    QProcessEnvironment,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFontMetrics,
    QImage,
    QPainter,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedLayout,
    QStackedWidget,
    QStyledItemDelegate,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import __version__, autostart, config, lineview, lock, sdr, skymap
from .config import MIN_SETI_CHANNELS

ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icon-256.png")


class Poller(QThread):
    """Collects everything one refresh needs, off the GUI thread."""
    done = Signal(object)
    part = Signal(object)       # the index alone, before the files: status paints at once

    def __init__(self, node, want_scan, running=False, cfg=None, want_block=None,
                 want_log=False):
        super().__init__()
        self.node = node
        self.cfg = cfg
        self.want_scan = want_scan
        self.want_block = want_block
        self.want_log = want_log
        self.running = running
        self.cancel = False                 # set when the user moves to another node

    def _stopped(self):
        return self.cancel

    def run(self):
        try:
            d = self._collect()
        except Exception as e:              # a bad file must not freeze every panel
            d = {"index": None, "error": str(e)}
        if not self.cancel:
            self.done.emit(d)

    def _collect(self):
        n = self.node
        idx = n.index()
        if idx is None and n.remote:
            return {"index": None}          # unreachable: no point waiting on every file
        if n.remote and not self.cancel:
            self.part.emit({"index": idx, "partial": True})
        # tables grow or get rewritten every block, so on a remote node they are refreshed
        # every 10 minutes, not every poll; the cached copy is reused in between
        slow_ok = (not n.remote) or (time.time() - getattr(n, "slow_at", 0) > 600)
        # fetches within a stage run side by side; a slow link is paid once per stage
        hl = (idx or {}).get("hline") if n.remote else None
        st = self._stopped
        slow = getattr(n, "slow", {"scans": ([], []), "cands": ([], []), "blocks": ([], [])})
        d = {"index": idx, "scans": slow["scans"], "cands": slow["cands"],
             "blocks": slow.get("blocks", ([], [])), "log": None,
             "dish": None if n.remote else config.pointing(self.cfg)["dish"]}

        def stage(jobs):
            """Fetch one group of files side by side, then hand the GUI what is in so far.
            Stages run in order of what the user looks at first: a far node on a slow link
            shows its waterfall before its pictures, and its pictures before its tables."""
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                futs = {k: ex.submit(fn) for k, fn in jobs.items()}
                d.update({k: f.result() for k, f in futs.items()})
            if n.remote and not self.cancel:
                self.part.emit(dict(d, partial=True))

        stage({"npz": lambda: n.get("latest.npz", st)})
        jobs = {"hl_cal": (lambda: n.get("hline/latest.png", st)) if hl is None or hl.get("latest")
                else (lambda: None),
                "hl_raw": (lambda: n.get("hline/latest_raw.png", st))
                if hl is None or hl.get("latest_raw") else (lambda: None),
                "map3d": (lambda: n.get("hline/map3d.png", st))
                if hl is None or hl.get("map3d") else (lambda: None),
                "hist": (lambda: n.history())
                if hl is None or hl.get("map3d") else (lambda: None)}
        if self.want_scan:
            f = self.want_scan
            jobs["sel_cal"] = lambda: n.get(f"hline/{f}.png", st)
            jobs["sel_raw"] = lambda: n.get(f"hline/{f}_raw.png", st)
            jobs["sel_hdr"] = lambda: n.get(f"hline/{f}.header", st)
        if self.want_block:
            jobs["sel_block"] = lambda: n.get(f"waterfalls/{self.want_block}.png", st)
        stage(jobs)
        # a scan newer than the list: the list is fetched with it, once, so the plot, the
        # banner and the list show the same scan
        h, held = d.get("hist"), slow["scans"][1]
        newest = float(h["t"].max()) if h is not None and h.size else 0.0
        fresh = not slow_ok and newest > getattr(n, "scan_seen", 0.0)
        if fresh:
            n.scan_seen = newest
            last = scan_unix(held[-1]) if held else None
            fresh = last is None or newest > last + lineview.MATCH_S
        jobs = {}
        if slow_ok or fresh:
            jobs["_scans"] = lambda: whole_rows(n.csv_rows("hline/scans.csv", st), 1, SCAN_FILE)
        if slow_ok:
            jobs["_cands"] = lambda: n.csv_rows("candidates.csv", st)
            jobs["_blocks"] = lambda: self._blocks(n, idx, st)
        if self.running:
            pass                            # the local child appends its own output live
        elif not n.remote:
            jobs["log"] = lambda: n.tail("survey.log", 20000)
        elif self.want_log and idx and idx.get("tail"):
            # only while the Log tab is open: metered links
            jobs["log"] = lambda: n.get("survey.log?tail=8000", st)
        if jobs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                futs = {k: ex.submit(fn) for k, fn in jobs.items()}
                d.update({k: f.result() for k, f in futs.items()})
        if (slow_ok or fresh) and self.cancel:
            d.pop("_scans", None)
            return d                        # abandoned: the cached tables stay as they were
        if fresh:
            scans = d.pop("_scans")
            if scans[1]:
                n.slow = dict(slow, scans=scans)
                d["scans"] = scans
        if slow_ok:
            n.slow_at = time.time()
            n.scan_seen = max(newest, getattr(n, "scan_seen", 0.0))
            blocks = d.pop("_blocks")
            n.slow = {"scans": d.pop("_scans"), "cands": d.pop("_cands"),
                      "blocks": blocks if blocks is not None else slow.get("blocks", ([], []))}
            d.update({"scans": n.slow["scans"], "cands": n.slow["cands"],
                      "blocks": n.slow["blocks"]})
        return d

    @staticmethod
    def _blocks(n, idx, stop=None):
        """Block list: blocks.csv, topped up from the waterfall folder while the csv is
        still short (a node updated today has thousands of older pictures and no rows
        for them). Once the csv has 200 rows the folder is not listed any more."""
        files = (idx or {}).get("files") or {}
        has_csv = files.get("blocks.csv")
        head, rows = (whole_rows(n.csv_rows("blocks.csv", stop), 0, BLOCK_UTC)
                      if has_csv or not n.remote else ([], []))
        if has_csv and not head:
            return None               # the node has the file but the fetch failed: keep the table
        if len(rows) >= 200:
            return head, rows
        names = []
        if n.remote:
            if not idx:
                return None
            b = n.get("waterfalls/", stop)
            if b is None:
                return None
            try:
                names = json.loads(b)
            except ValueError:
                names = []
        else:
            with contextlib.suppress(OSError):
                names = os.listdir(os.path.join(n.base, "waterfalls"))
        have = {r[0] for r in rows if r}
        extra = [[f[:-4], "", f, "", "", "", ""] for f in sorted(names)
                 if f.endswith(".png") and f[:-4] not in have]
        head = head or ["utc", "local", "thumb", "hits", "carriers", "top_snr", "center_hz"]
        return head, sorted(extra + rows, key=lambda r: r[0])


class Call(QThread):
    """Runs one blocking call (a node fetch, a request) off the GUI thread."""
    done = Signal(object)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn())
        except Exception as e:
            self.done.emit(e)


class Probe(QThread):
    done = Signal(object)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg

    def run(self):
        self.done.emit(sdr.probe(self.cfg))


def clean_index(idx):
    """A node's index as the window reads it, or None when it is not one. An address can
    answer with anything: a part of the wrong kind is left out, and shows as '-'."""
    if not isinstance(idx, dict):
        return None
    idx = {k: v for k, v in idx.items()
           if k not in ("status", "curate", "files", "hline") or isinstance(v, dict)}
    if "status" in idx:
        s = idx["status"] = dict(idx["status"])
        for k in ("ts", "dwell_s", "cal_s", "center_hz", "chan_bw_hz", "footprint_mb"):
            try:
                ok = type(s.get(k)) in (int, float) and math.isfinite(s[k])
            except OverflowError:       # a whole number too long for the clock or the dial
                ok = False
            if not ok:
                s.pop(k, None)
        for k in ("dish", "site"):
            if not isinstance(s.get(k), dict):
                s.pop(k, None)
    return idx


def table_rows(b):
    """The rows of a node's table from its bytes. No field of these tables is quoted: a
    stray quote in a damaged row must not take the rows after it as its own text."""
    text = b.replace(b"\0", b"").decode(errors="replace")
    try:
        return list(csv.reader(io.StringIO(text), quoting=csv.QUOTE_NONE))
    except csv.Error:
        return []


class Node:
    """A state directory, local (path) or remote (http://host:port)."""

    def __init__(self, name, base, token=""):
        self.name = name
        self.base = base
        self.token = token or ""
        self.remote = base.startswith("http")

    def history(self, days=7):
        """The multi-day plot rows, for the plot the user can turn. A remote node sends
        only the scans newer than the last one held, checked at most once a minute.
        None when the node has none, or its software is too old to send them."""
        from . import map3d
        try:
            if not self.remote:
                p = os.path.join(self.base, "hline", map3d.HISTORY)
                key = (os.path.getmtime(p), os.path.getsize(p)) if os.path.exists(p) else None
                if key != getattr(self, "_hist_key", None):
                    self._hist_key = key
                    self._hist = map3d.load(os.path.join(self.base, "hline")) if key else None
                return self._hist
            held = getattr(self, "_hist", None)
            if time.time() - getattr(self, "_hist_at", 0) < 60:
                return held
            self._hist_at = time.time()
            after = (float(held["t"].max()) if held is not None and held.size
                     else time.time() - days * 86400.0)
            req = urllib.request.Request(f"{self.base}/hline/history.dat?after={after:.3f}")
            with urllib.request.urlopen(req, timeout=10) as r:
                if r.headers.get("X-Aquila-After") != "1":
                    return None             # an older node: it would send the whole file
                b = r.read()
            new = np.frombuffer(b[:len(b) // map3d.ROW.itemsize * map3d.ROW.itemsize],
                                map3d.ROW).copy()
            # the time went out rounded to a millisecond: never take a row twice
            new = new[new["t"] > after]
            rows = new if held is None else np.concatenate([held, new])
            rows = rows[rows["t"] >= time.time() - days * 86400.0 - 3600]
            self._hist = rows
            return rows
        except urllib.error.HTTPError as e:
            if e.code == 429:
                self.over_budget = True
                return getattr(self, "_hist", None)
            return None
        except Exception:
            return getattr(self, "_hist", None)

    def request_cal(self):
        """Ask a remote node for a calibration. Returns (ok, message)."""
        req = urllib.request.Request(f"{self.base}/cal", data=b"", method="POST",
                                     headers={"X-Aquila-Token": self.token})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status == 200, "queued"
        except urllib.error.HTTPError as e:
            return False, {403: "wrong control token", 404: "this node's software is too old "
                           "to accept calibration requests",
                           409: "the node is not observing right now"}.get(
                               e.code, f"node said {e.code}")
        except Exception as e:
            return False, f"node unreachable: {e}"

    def get(self, rel, stop=None):
        """Remote files are fetched with If-Modified-Since: an unchanged file costs a
        few hundred bytes, which is what keeps a metered node inside its daily budget.
        stop() true while reading abandons the transfer (the user moved to another node)."""
        try:
            if self.remote:
                cache = self.__dict__.setdefault("_cache", {})
                # a cached copy older than this is refetched in full even if the node
                # says "not modified": a clock step on the node could otherwise answer
                # 304 forever and freeze every pane on a stale spectrum
                c = cache.get(rel)
                if c and time.time() - c[2] > 900:
                    cache.pop(rel, None)
                    c = None
                req = urllib.request.Request(f"{self.base}/{rel}")
                if c:
                    req.add_header("If-Modified-Since", c[0])
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        chunks = []
                        while True:
                            if stop is not None and stop():
                                return None
                            b = r.read(16384)
                            if not b:
                                break
                            chunks.append(b)
                        data = b"".join(chunks)
                        self.over_budget = False
                        lm = r.headers.get("Last-Modified")
                        if lm:
                            cache[rel] = (lm, data, time.time())
                        return data
                except urllib.error.HTTPError as e:
                    if e.code == 304 and c:
                        return c[1]
                    if e.code == 429:
                        self.over_budget = True
                        return c[1] if c else None
                    return None
            with open(os.path.join(self.base, rel), "rb") as f:
                return f.read()
        except Exception:
            return None

    def tail(self, rel, nbytes):
        try:
            p = os.path.join(self.base, rel)
            with open(p, "rb") as f:
                f.seek(max(0, os.path.getsize(p) - nbytes))
                return f.read()
        except Exception:
            return None

    def index(self):
        if self.remote:
            b = self.get("index.json")
            try:
                return clean_index(json.loads(b)) if b else None
            except ValueError:
                return None
        from .api import index
        return clean_index(index(self.base)) if os.path.isdir(self.base) else {}

    def csv_rows(self, rel, stop=None):
        b = self.get(rel, stop)
        if not b:
            return [], []
        rows = [r for r in table_rows(b) if r]
        return (rows[0], rows[1:]) if rows else ([], [])


class ButtonDelegate(QStyledItemDelegate):
    """Draws a table cell as a coloured button and reports clicks. One delegate serves
    thousands of rows; real QPushButtons per row would not."""
    clicked = Signal(int, int)

    def __init__(self, color, parent=None):
        super().__init__(parent)
        self.color = QColor(color)

    def paint(self, painter, option, index):
        text = index.data()
        if not text:
            return
        r = option.rect.adjusted(4, 3, -4, -3)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(self.color)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(r, 4, 4)
        painter.setPen(Qt.white)
        painter.drawText(r, Qt.AlignCenter, text)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton \
                and index.data():
            self.clicked.emit(index.row(), index.column())
            return True
        return False


class Downloader(QThread):
    """Copies one scan or block out of a node into a folder of the user's choice:
    the plot(s), the raw files, and a plain CSV anyone can open."""
    done = Signal(str)

    def __init__(self, node, kind, key, dest, filters=False):
        super().__init__()
        self.node, self.kind, self.key, self.dest = node, kind, key, dest
        self.filters = filters            # node serves hits.csv?utc=... (api "tail" flag)

    def run(self):
        try:
            got = self._hline() if self.kind == "hline" else self._block()
        except Exception as e:
            self.done.emit(f"Download failed: {e}")
            return
        if not got:
            self.done.emit("Nothing could be fetched for that entry (files already rotated "
                           "out on the node, or the node is unreachable).")
        else:
            self.done.emit("Saved to {}:\n\n{}".format(self.dest, "\n".join(got)))

    def _save(self, rel, name=None):
        b = self.node.get(rel)
        if not b:
            return None
        name = name or os.path.basename(rel)
        with open(os.path.join(self.dest, name), "wb") as f:
            f.write(b)
        return name

    def _hline(self):
        f = self.key
        got = [x for x in (self._save(f"hline/{f}_raw.png"), self._save(f"hline/{f}.png"),
                           self._save(f"hline/{f}.dat"), self._save(f"hline/{f}.header"),
                           self._save(f"hline/{f}_ref.dat"), self._save(f"hline/{f}_ref.header"))
               if x]
        dat, hdr = f"{f}.dat", f"{f}.header"
        if dat in got and hdr in got:
            obs = {}
            for line in open(os.path.join(self.dest, hdr)):
                k, _, v = line.strip().partition("=")
                obs[k] = v
            chans = int(obs["channels"])
            w = np.fromfile(os.path.join(self.dest, dat), dtype=np.float32)
            w = w[:w.size // chans * chans].reshape(-1, chans)
            f0 = float(obs["frequency"])
            freq = f0 + (np.arange(chans) - chans / 2.0) * float(obs["bandwidth"]) / chans
            vel = 299792.458 * (1420405751.768 - freq) / 1420405751.768
            name = f"{f}.csv"
            with open(os.path.join(self.dest, name), "w", newline="") as fh:
                wr = csv.writer(fh)
                wr.writerow(["channel", "freq_mhz", "velocity_kms", "power_mean"] +
                            [f"row{i}" for i in range(w.shape[0])])
                mean = w.mean(axis=0)
                for i in range(chans):
                    wr.writerow([i, f"{freq[i] / 1e6:.6f}", f"{vel[i]:.2f}", f"{mean[i]:.6g}"] +
                                [f"{v:.6g}" for v in w[:, i]])
            got.append(name)
        return got

    def _block(self):
        utc = self.key
        got = [x for x in (self._save(f"waterfalls/{utc}.png"),) if x]
        rows = []
        if self.node.remote and not self.filters:
            got.append("(hits list skipped: this node's software is too old to filter "
                       "hits.csv by block, and the whole table is too big for its link)")
            return got
        for rel in ("hits.csv", "rfi.csv"):
            b = self.node.get(f"{rel}?utc={utc}" if self.node.remote else rel)
            if not b:
                continue
            r = table_rows(b)
            if r and not rows:
                rows.append(r[0] + ["kind"])
            kind = "candidate" if rel == "hits.csv" else "carrier"
            rows += [x + [kind] for x in r[1:] if x and x[0] == utc]
        if len(rows) > 1:
            name = f"{utc}_hits.csv"
            with open(os.path.join(self.dest, name), "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows(rows)
            got.append(name)
        return got


def _lan_ip():
    """This computer's address on the local network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "this-computer"


def pixmap_from(data):
    if not data:
        return None
    img = QImage.fromData(data)
    return QPixmap.fromImage(img) if not img.isNull() else None


def autocrop(pm, tol=12, pad=6):
    """Trim the plain margin around a figure (virgo's PNGs are mostly margin)."""
    if pm is None:
        return None
    img = pm.toImage().convertToFormat(QImage.Format_RGB32)
    w, h = img.width(), img.height()
    a = np.frombuffer(img.constBits(), np.uint8).reshape(h, img.bytesPerLine() // 4, 4)[:, :w, :3]
    bg = a[0, 0].astype(int)
    diff = np.abs(a.astype(int) - bg).max(axis=2) > tol
    rows, cols = np.where(diff.any(axis=1))[0], np.where(diff.any(axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return pm
    y0, y1 = max(0, rows[0] - pad), min(h, rows[-1] + pad + 1)
    x0, x1 = max(0, cols[0] - pad), min(w, cols[-1] + pad + 1)
    return pm.copy(int(x0), int(y0), int(x1 - x0), int(y1 - y0))


def stamp(utc, node_local=""):
    """One way of writing a time everywhere: the node's own clock, then UTC.
    '20260929T131944Z', '2026-09-29 18:49:44' -> '2026-09-29 18:49:44 node time (13:19:44 UTC)'."""
    u = ""
    if utc and len(utc) >= 15:
        u = f"{utc[9:11]}:{utc[11:13]}:{utc[13:15]} UTC"
    if node_local and u:
        return f"{node_local} node time ({u})"
    if node_local:
        return f"{node_local} node time"
    if u:
        return f"{utc[0:4]}-{utc[4:6]}-{utc[6:8]} {u}"
    return ""


SCAN_FILE = re.compile(r"obs_\d{8}_\d{6}\.dat$")
BLOCK_UTC = re.compile(r"\d{8}T\d{6}Z$")


def whole_rows(table, col, shape):
    """(head, rows) of a node's table without the rows a crash or power cut left half
    written: those have no proper name in column `col` and are not listed."""
    head, rows = table
    return head, [r for r in rows if len(r) > col and shape.match(r[col])]


def scan_unix(row):
    """When a scans.csv row was written, as unix time. None when the row has no UTC."""
    m = re.search(r"(\d{4})(\d{2})(\d{2})[T_](\d{2})(\d{2})(\d{2})",
                  row[5] if row and len(row) > 5 else "")
    return _unix(m)


def _unix(m):
    """Unix time of six matched date and time fields. None for no match or no such day."""
    try:
        return calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)) if m else None
    except ValueError:
        return None


def node_tz(rows):
    """The node's clock in seconds east of UTC, from its newest scan (which carries both
    times). None when no scan does."""
    for r in rows[::-1][:5]:
        u = scan_unix(r)
        m = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})", r[0] if r else "")
        own = _unix(m)
        if u is not None and own is not None:
            return int(round((own - u) / 900.0)) * 900
    return None


def scan_time(fname):
    """'obs_20260929_180926.dat' -> '2026-09-29 18:09:26' (the node's clock)."""
    m = re.search(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", fname or "")
    return "{}-{}-{} {}:{}:{}".format(*m.groups()) if m else ""


def scan_when(row):
    """The time a scan is known by everywhere: the one in the list, when it ended, on the
    node's clock. (Its file is named for when it began.)"""
    if row and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", row[0].strip()):
        return row[0].strip()
    return scan_time(row[1]) if row and len(row) > 1 else ""


def _ago(s):
    """12 min, 5 h, 3 days."""
    if s == float("inf"):
        return "long"
    if s < 7200:
        return f"{int(s // 60)} min"
    return f"{int(s // 3600)} h" if s < 172800 else f"{int(s // 86400)} days"


class ImagePane(QLabel):
    def __init__(self, text):
        super().__init__(text)
        self._placeholder = text
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(200, 120)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._pm = None

    def set_data(self, data):
        if data is not None and data == getattr(self, "_data", None):
            return
        self._data = data
        self._pm = autocrop(pixmap_from(data))
        if self._pm is None:
            self.setPixmap(QPixmap())
            self.setText(self._placeholder)
        self._fit()

    def resizeEvent(self, e):
        self._fit()
        super().resizeEvent(e)

    def _fit(self):
        if self._pm:
            pm = self._pm.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.setPixmap(pm)

    def aspect(self, default):
        """Width over height of the picture held, so a box can be cut to fit it."""
        return self._pm.width() / max(1, self._pm.height()) if self._pm else default


def _canvas():
    """A plot that fills whatever box it is put in, or None without the plotting backend."""
    try:
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
    except Exception:
        return None
    c = FigureCanvasQTAgg(Figure(dpi=100, layout="constrained"))
    c.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
    c.setMinimumSize(120, 80)
    return c


class ElideLabel(QLabel):
    """One line that shortens itself in the middle when there is not room for all of it."""

    def minimumSizeHint(self):
        return QSize(80, super().minimumSizeHint().height())

    def paintEvent(self, e):
        r = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideMiddle, r.width())
        QPainter(self).drawText(r, Qt.AlignLeft | Qt.AlignVCenter, text)


class LinePane(QWidget):
    """The calibrated line, drawn here at the size of its box from the row the node keeps
    of each scan. Without that row (an older node, an older scan) it shows the picture
    the node drew."""

    def __init__(self, text):
        super().__init__()
        self.image = ImagePane(text)
        self._stack = QStackedLayout(self)
        self._stack.addWidget(self.image)
        self.canvas = _canvas()
        self._key = None
        if self.canvas is not None:
            self._stack.addWidget(self.canvas)

    # the image pane's interface, so the window treats both panes alike
    def set_data(self, data):
        self.image.set_data(data)
        if data is None:
            self._stack.setCurrentWidget(self.image)

    def setText(self, text):
        self.image.setText(text)

    def text(self):
        return self.image.text()

    def set_row(self, row, rms=0.0, kms=0.0, db=0.0, title=()):
        """Draw a scan from its row. False, and the node's picture shows, when it cannot."""
        ok = self.canvas is not None and row is not None
        if ok:
            key = (float(row["t"]), rms, kms, db, title)
            if key != self._key:
                ok = lineview.draw_line(self.canvas.figure, row["spec"], rms, kms, db, title)
                self._key = key if ok else None
                self.canvas.draw_idle()
        self._stack.setCurrentWidget(self.canvas if ok else self.image)
        return ok


class DayPane(QWidget):
    """The line over the last 24 h, velocity against time, from the node's scan rows."""
    EMPTY = "Builds up as scans come in."

    def __init__(self):
        super().__init__()
        self.note = QLabel(self.EMPTY)
        self.note.setAlignment(Qt.AlignCenter)
        self._stack = QStackedLayout(self)
        self._stack.addWidget(self.note)
        self.canvas = _canvas()
        self._key = None
        if self.canvas is not None:
            self._stack.addWidget(self.canvas)

    def set_rows(self, rows, tz_s=None, mark=None):
        if self.canvas is None:
            return
        if rows is None or not rows.size:
            self._key = None
            self._stack.setCurrentWidget(self.note)
            return
        # the quarter hour is in the key: the 24 h keep moving when no scan comes in
        key = (int(rows.size), float(rows["t"].max()), tz_s, mark, int(time.time() // 900))
        if key == self._key:
            return
        self._key = key
        ok = lineview.draw_day(self.canvas.figure, rows, tz_s, mark)
        self.canvas.draw_idle()
        self._stack.setCurrentWidget(self.canvas if ok else self.note)


class LineBoard(QWidget):
    """The Hydrogen line tab under its banner. Top: the line, and the sky map beside it.
    Below: the last 24 h, virgo's raw picture, the scans. Each box is cut to what it
    shows (the sky map is twice as wide as tall, virgo's picture keeps its shape) and the
    drawn plots take the rest, so no box is left part empty at any window size."""
    GAP = 6

    def __init__(self, line, sky, day, raw, scans, sky_map, raw_pane, scans_width):
        super().__init__()
        self.line, self.sky, self.day, self.raw, self.scans = line, sky, day, raw, scans
        self.sky_map, self.raw_pane, self.scans_width = sky_map, raw_pane, scans_width
        for b in (line, sky, day, raw, scans):
            b.setParent(self)
        self.setMinimumSize(960, 480)             # below this the plots' labels do not fit

    @staticmethod
    def _chrome(box):
        """What a group box adds around the widget in it: (width, height)."""
        a, b = box.contentsMargins(), box.layout().contentsMargins()
        return (a.left() + a.right() + b.left() + b.right(),
                a.top() + a.bottom() + b.top() + b.bottom())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.place()

    def place(self):
        W, H, g = self.width(), self.height(), self.GAP
        # the sky map sets the top row: as tall as its map and the text under it need
        cw, ch = self._chrome(self.sky)
        ws = min(max(int(W * 0.39), 360), 860)
        h1 = self.sky_map.height_for(ws - cw) + ch
        most = int(H * 0.56)
        if h1 > most:
            ws, h1 = max(300, ws - 2 * (h1 - most)), most
        h2 = H - h1 - g
        both = not self.line.isHidden() and not self.raw.isHidden()
        # with one of the two plots missing, the one there has the large box
        (self.raw if self.line.isHidden() else self.line).setGeometry(0, 0, W - ws - g, h1)
        self.sky.setGeometry(W - ws, 0, ws, h1)
        wt = min(max(self.scans_width(W), 380), int(W * 0.48))
        x = W - wt
        self.scans.setGeometry(x, h1 + g, wt, h2)
        if both:
            cw, ch = self._chrome(self.raw)
            wr = int((h2 - ch) * self.raw_pane.aspect(1.417)) + cw
            title = self.raw.fontMetrics().horizontalAdvance(self.raw.title()) + 20
            wr = max(160, title, min(wr, x - 2 * g - 300))
            x -= g + wr
            self.raw.setGeometry(x, h1 + g, wr, h2)
        self.day.setGeometry(0, h1 + g, x - g, h2)


class Map3DPane(QWidget):
    """The multi-day plot. Two boxes: the surface the user turns, with its own buttons,
    and the map beside it that only looks. Until the node sends its rows (or when the
    plotting backend is missing) it shows the picture the node drew instead."""
    HOME = (32, -60)
    ZOOM = 1.15                    # the size of the first view, where the box has the room

    def __init__(self, text, lsr=False, stack=False):
        super().__init__()
        self.lsr = lsr             # the rows it is given are on the LSR velocity axis
        self.stack = stack         # the days are stacked into one turn of the sky
        self._ra = None
        self.image = ImagePane(text)
        self._stack = QStackedLayout(self)
        self._stack.addWidget(self.image)
        self.canvas = self.fig = self.ax = None
        self._rows = self._key = None
        self._title = ""
        self._drawn = None
        self._zoom = self.ZOOM
        self._fit = 1.0            # below 1: the box is too narrow for the full size
        self.log = None            # the window's log, for the view trace
        self.noted = None          # called with the heading after each draw
        self._view = None          # (elev, azim, roll) after the last user action or redraw
        try:
            from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
            from matplotlib.figure import Figure
        except Exception:
            return
        self.fig = Figure(figsize=(8.5, 6.0), dpi=100)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.canvas.mpl_connect("button_release_event", self._released)
        self.canvas.mpl_connect("button_press_event", self._pressed)
        self.canvas.mpl_connect("resize_event", lambda e: self._sized.start())
        self._sized = QTimer(self, singleShot=True, interval=150)   # once the dragging rests
        self._sized.timeout.connect(self._resized)
        self.fig2 = Figure(figsize=(5.5, 6.0), dpi=100, layout="constrained")
        self.canvas2 = FigureCanvasQTAgg(self.fig2)
        for c in (self.canvas, self.canvas2):
            c.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            c.setMinimumSize(200, 200)
        # the point under the mouse: a dot on it and its time, velocity and power beside it
        self._tips = {}
        for c, fn in ((self.canvas, self._hover), (self.canvas2, self._hover_map)):
            tip, dot = QLabel(c), QLabel(c)
            tip.setStyleSheet("background: rgba(255, 255, 255, 235); color: black; "
                              "border: 1px solid #808080; border-radius: 3px; padding: 2px 6px;")
            dot.setFixedSize(9, 9)
            dot.setStyleSheet("background: #d03030; border: 1px solid white; border-radius: 4px;")
            for w in (tip, dot):
                w.setAttribute(Qt.WA_TransparentForMouseEvents)
                w.hide()
            self._tips[c] = (tip, dot)
            c.mpl_connect("motion_notify_event", fn)
            c.mpl_connect("figure_leave_event", self._hover_off)
            c.mpl_connect("draw_event", self._hover_off)
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        self.heading = QLabel("")
        self.heading.setAlignment(Qt.AlignCenter)
        self.heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        col.addWidget(self.heading)
        row = QHBoxLayout()
        row.setSpacing(10)
        box = QGroupBox("3D view: drag to turn, right drag to zoom, double click to reset")
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 6, 6, 6)
        v.addWidget(self.canvas, 1)
        bar = QHBoxLayout()
        for label, tip, fn in (("Reset view", "Back to the first view", self.reset_view),
                               ("Zoom in", "", lambda: self.zoom(1.25)),
                               ("Zoom out", "", lambda: self.zoom(0.8)),
                               ("Left", "Turn a step to the left", lambda: self.turn(-15, 0)),
                               ("Right", "Turn a step to the right", lambda: self.turn(15, 0)),
                               ("Up", "Look from higher", lambda: self.turn(0, 10)),
                               ("Down", "Look from lower", lambda: self.turn(0, -10)),
                               ("Save image", "Save this view as a PNG", self.save_png)):
            b = QPushButton(label)
            b.setToolTip(tip or label)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addStretch(1)
        v.addLayout(bar)
        row.addWidget(box, 3)
        box2 = QGroupBox("Map of the same days")
        if stack:
            box.setTitle(("Stacked, LSR velocity" if lsr else "Stacked") + ": " + box.title()[9:])
            box2.setTitle("Map of the same stack")
        v2 = QVBoxLayout(box2)
        v2.setContentsMargins(6, 6, 6, 6)
        v2.addWidget(self.canvas2, 1)
        row.addWidget(box2, 2)
        col.addLayout(row, 1)
        self._stack.addWidget(page)
        self.page = page

    # the image pane's interface, so the window treats both panes alike
    def set_data(self, data):
        self.image.set_data(data)
        if data is None:
            self._rows = self._key = self._drawn = None
            self._stack.setCurrentWidget(self.image)

    def setText(self, text):
        self.image.setText(text)

    def text(self):
        return self.image.text()

    @property
    def _placeholder(self):
        return self.image._placeholder

    def set_rows(self, rows, title="", tag=None, ra=None):
        if self.canvas is None or rows is None or not rows.size:
            return
        key = (int(rows.size), float(rows["t"].max()), title, tag)
        if key == self._key:
            return
        self._rows, self._key, self._title, self._ra = rows, key, title, ra
        if self.isVisible():
            self._draw()

    def showEvent(self, e):
        # coming to this tab always starts from the standard view
        super().showEvent(e)
        if self._rows is not None and self._drawn != self._key:
            self._draw()
        elif self.ax is not None:
            self.reset_view()

    def _draw(self):
        from . import map3d
        view = (self.ax.elev, self.ax.azim) if self.ax is not None else None
        try:
            ax = map3d.draw(self.fig, self._rows, self._title, light=True, fig2=self.fig2,
                            lsr=self.lsr, ra=self._ra if self.stack else None)
        except Exception:
            ax = None
        if ax is None:
            self.ax = None
            self._stack.setCurrentWidget(self.image)
            return
        self.ax = ax
        if view is not None:
            ax.view_init(elev=view[0], azim=view[1])
        self._refit()
        map3d.lay(ax)
        self._trace("redraw", expect=view)
        self.heading.setText(f"{self._title}   {getattr(ax, '_aquila_note', '')}".strip())
        if self.noted is not None:
            self.noted(self.heading.text())
        self._drawn = self._key
        self._stack.setCurrentWidget(self.page)
        self.canvas.draw_idle()
        self.canvas2.draw_idle()

    def _apply_zoom(self):
        if self.ax is not None:
            from . import map3d
            with contextlib.suppress(TypeError):
                self.ax.set_box_aspect(map3d.BOX, zoom=self._zoom * self._fit)

    def _refit(self):
        """The numbers and labels of the first view stay inside the box whatever its shape
        and however the view is turned. Zooming in past that is the user's own choice."""
        if self.ax is not None:
            from . import map3d
            self._fit = map3d.fit(self.ax, self.ZOOM) / self.ZOOM
            self._apply_zoom()

    def _resized(self):
        if self.ax is not None and self.isVisible():
            self._refit()
            self.canvas.draw_idle()

    def _relay(self):
        if self.ax is not None:
            from . import map3d
            map3d.lay(self.ax)
            self.canvas.draw_idle()

    def _angles(self):
        return (round(float(self.ax.elev), 1), round(float(self.ax.azim), 1),
                round(float(getattr(self.ax, "roll", 0.0) or 0.0), 1))

    def _trace(self, why, expect=None):
        """Write the camera angles to the log. A redraw must leave the view exactly as the
        last user action left it; if it does not, say so, that is a plot turning itself."""
        if self.ax is None:
            return
        now = self._angles()
        moved = (self._view is not None and why == "redraw"
                 and any(abs(a - b) > 0.5
                         for a, b in zip(now[:2], self._view[:2], strict=True)))
        self._view = now
        if self.log is not None:
            msg = f"3D view {why}: elev {now[0]}, azim {now[1]}, roll {now[2]}"
            if moved:
                msg += "   VIEW CHANGED WITHOUT INPUT"
            if moved or why != "redraw":
                self.log(msg)

    def reset_view(self):
        if self.ax is not None:
            self._zoom = self.ZOOM
            self.ax.view_init(elev=self.HOME[0], azim=self.HOME[1])
            self._refit()
            self._relay()
            self._trace("reset")

    def zoom(self, factor):
        if self.ax is not None:
            self._zoom = min(4.0, max(0.4, self._zoom * factor))
            self._apply_zoom()
            self._relay()

    def turn(self, d_azim, d_elev):
        if self.ax is not None:
            self.ax.view_init(elev=self.ax.elev + d_elev, azim=self.ax.azim + d_azim)
            self._refit()
            self._relay()
            self._trace("button")

    def save_png(self):
        if self.ax is None:
            return
        from PySide6.QtWidgets import QFileDialog
        kind = ("-stacked-lsr" if self.lsr else "-stacked") if self.stack else "-3d"
        name = (self._title or "hydrogen-line") + kind + ".png"
        path, _ = QFileDialog.getSaveFileName(self, "Save image", name, "PNG image (*.png)")
        if path:
            self.fig.savefig(path, dpi=150, facecolor="white")

    def _hover_off(self, *_):
        for tip, dot in self._tips.values():
            tip.hide()
            dot.hide()

    def _show_tip(self, canvas, text, px, py):
        """The readout beside the figure pixel (px, py), which counts from the bottom left."""
        tip, dot = self._tips[canvas]
        ratio = float(getattr(canvas, "device_pixel_ratio", 1.0) or 1.0)
        x, y = px / ratio, canvas.height() - py / ratio
        dot.move(int(round(x)) - 4, int(round(y)) - 4)
        tip.setText(text)
        tip.adjustSize()
        tx = x + 12 if x + 12 + tip.width() <= canvas.width() else x - 12 - tip.width()
        ty = y - 12 - tip.height() if y - 12 - tip.height() >= 0 else y + 12
        tip.move(int(max(0, tx)), int(max(0, ty)))
        dot.show()
        tip.show()
        dot.raise_()
        tip.raise_()

    def _hover(self, e):
        from . import map3d
        hit = None
        if self.ax is not None and e.inaxes is self.ax and e.button is None:
            hit = map3d.pick(self.ax, e.x, e.y)
        if hit is None:
            self._hover_off()
            return
        self._show_tip(self.canvas, map3d.readout(*hit[:3], self.ax), hit[3], hit[4])

    def _hover_map(self, e):
        from . import map3d
        b = getattr(self.ax, "_aquila_map_ax", None) if self.ax is not None else None
        hit = map3d.pick_map(b, e.xdata, e.ydata) if b is not None and e.inaxes is b else None
        if hit is None:
            self._hover_off()
            return
        px, py = b.transData.transform((hit[0], hit[1]))
        self._show_tip(self.canvas2, map3d.readout(*hit, self.ax), px, py)

    def _pressed(self, e):
        self._hover_off()
        if e.dblclick and self.ax is not None and e.inaxes is self.ax:
            self.reset_view()

    def _released(self, e):
        # turning keeps the order the surface was laid in for the old view: lay it again
        if self.ax is not None and e.inaxes is self.ax:
            self._refit()
            self._relay()
            self._trace("after drag")


class StackPane(QWidget):
    """The days of the multi-day plot stacked into one turn of the sky: as measured on
    top, and on the LSR velocity axis below."""

    def __init__(self, text):
        super().__init__()
        self.image = ImagePane(text)
        self._stack = QStackedLayout(self)
        self._stack.addWidget(self.image)
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        self.heading = QLabel("")
        self.heading.setAlignment(Qt.AlignCenter)
        self.heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        col.addWidget(self.heading)
        self.raw = Map3DPane(text, stack=True)
        self.lsr = Map3DPane(text, lsr=True, stack=True)
        for p in (self.raw, self.lsr):
            if p.canvas is not None:
                p.heading.hide()
            col.addWidget(p, 1)
        self.raw.noted = self.heading.setText
        self._stack.addWidget(page)
        self.page = page

    def set_data(self, data):
        if data is None:
            for p in (self.raw, self.lsr):
                p.set_data(None)
            self._stack.setCurrentWidget(self.image)

    def setText(self, text):
        self.image.setText(text)

    def text(self):
        return self.image.text()

    def set_rows(self, rows, shifted, ra, title="", tag=None):
        """rows as measured, the same rows on the LSR velocity axis, and the right
        ascension of the beam for each, in hours."""
        if self.raw.canvas is None or rows is None or not rows.size:
            return
        self.raw.set_rows(rows, title, tag, ra)
        self.lsr.set_rows(shifted, title, tag, ra)
        self._stack.setCurrentWidget(self.page)


class SkyMap(QWidget):
    """Equatorial map, RA increasing to the left like the sky. Galactic plane band,
    the beam to scale, its drift track, and the pointing numbers underneath."""

    def __init__(self):
        super().__init__()
        import pyqtgraph as pg
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)                         # macOS gives -1 when it is not set
        self.plot = pg.PlotWidget()
        self.plot.setAspectLocked(True)
        self.plot.setMouseEnabled(False, False)
        self.plot.hideButtons()
        self.plot.getViewBox().disableAutoRange()
        self.plot.setBackground("#1c1c1c")        # the sky is dark: no white frame round it
        for side in ("left", "bottom"):
            self.plot.getAxis(side).setPen("#8a8a8a")
            self.plot.getAxis(side).setTextPen("#e0e0e0")
        self._full_sky()
        self._hours = 0
        self._hour_ticks(3)
        self.plot.getAxis("left").setTicks([[(d, f"{d:+d}") for d in range(-60, 61, 30)]])
        self.img = pg.ImageItem()
        self.plot.addItem(self.img)
        for b in (-10, 0, 10):
            ra, dec = skymap.plane_track(b)
            pen = pg.mkPen("#e08a3c", width=2 if b == 0 else 1,
                           style=Qt.SolidLine if b == 0 else Qt.DotLine)
            for xs, ys in skymap.split_wrap(self._x(ra), dec):
                self.plot.plot(xs, ys, pen=pen)
        gra, gdec = skymap.galactic_to_radec([0.0], [0.0])
        self.plot.plot([float(self._x(gra[0]))], [float(gdec[0])], pen=None, symbol="star",
                       symbolSize=12, symbolBrush="#e08a3c", symbolPen=None)
        self.beam = pg.QtWidgets.QGraphicsEllipseItem()
        self.beam.setPen(pg.mkPen("#3070c0", width=2))
        self.plot.addItem(self.beam)
        self.cross = self.plot.plot([], [], pen=None, symbol="+", symbolSize=12,
                                    symbolPen=pg.mkPen("#3070c0", width=2))
        self.label = pg.TextItem("", color="#3070c0", anchor=(0.5, 1.2))
        self.plot.addItem(self.label)
        # the map's box changes after it is first drawn (its axis finds its width)
        self.plot.getViewBox().sigResized.connect(lambda *_: self._place_label())
        lay.addWidget(self.plot)
        self.info = QLabel("Set the site location in Settings to see where the dish points.")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)
        self.credit = QLabel("")
        self.credit.setWordWrap(True)
        self.credit.setStyleSheet("color: #777;")
        lay.addWidget(self.credit)
        lay.addStretch(1)
        self._bg_done = False
        self._name, self._at = "", (0.0, 0.0, 0.0)

    def _place_label(self):
        """The node's name by the beam: above it, or below near the top of the map, and
        moved sideways as far as it takes to stay on the map."""
        if not self._name:
            return
        x, y, bw = self._at
        vb = self.plot.getViewBox()
        (x0, x1), per_px = vb.viewRange()[0], 0.0
        if vb.width() > 0:
            per_px = (x1 - x0) / vb.width()
        room = (x1 - x0) / per_px if per_px else 0.0
        fm = QFontMetrics(self.label.textItem.font())
        self.label.setText(self._name)
        lim = int(room) - 8
        for _ in range(4 if room > 40 else 0):
            # shortened by the label's own drawn width: font measures alone can be short
            self.label.setText(fm.elidedText(self._name, Qt.ElideRight, lim))
            over = self.label.boundingRect().width() - room
            if over <= 0:
                break
            lim -= int(over) + 1
        w = (self.label.boundingRect().width() + 4) * per_px
        a = 0.5
        if w > 0:
            a = min(max(0.5, 1.0 - (x1 - x) / w), max(0.0, (x - x0) / w))
        up = y + bw / 2 < 60
        self.label.setAnchor((a, 1.2 if up else -0.2))
        self.label.setPos(x, y + bw / 2 if up else y - bw / 2)

    @staticmethod
    def _x(ra_deg):
        return -(((np.asarray(ra_deg, float) + 180.0) % 360.0) - 180.0)

    def _full_sky(self):
        self.plot.getViewBox().setRange(xRange=(-180, 180), yRange=(-90, 90), padding=0)

    def _hour_ticks(self, step):
        """Right ascension labels every `step` hours."""
        if step != self._hours:
            self._hours = step
            self.plot.getAxis("bottom").setTicks(
                [[(-180 + 15 * h, f"{(12 - h) % 24}h") for h in range(0, 25, step)]])

    def _text_h(self, w):
        """Height of the text under the map, at this width."""
        return (self.info.heightForWidth(w) + self.credit.heightForWidth(w)
                + 3 * self.layout().spacing())

    def height_for(self, w):
        """The height at which the map fills this width, with its text under it."""
        return w // 2 + 44 + self._text_h(w)

    def _resized(self):
        self._full_sky()
        self._place_label()

    def resizeEvent(self, e):
        QTimer.singleShot(0, self._resized)
        want = self.width() // 2 + 44
        room = self.height() - self._text_h(self.width())
        high = max(120, min(want, room))
        self.plot.setFixedHeight(high)
        # a small map has no room for a label every 3 h
        per_h = min((self.width() - 50) / 24.0, (high - 44) / 12.0)
        self._hour_ticks(3 if 3 * per_h >= 1.5 * self.fontMetrics().horizontalAdvance("21h")
                         else 6)
        super().resizeEvent(e)

    def load_background(self):
        if self._bg_done:
            return
        self._bg_done = True
        self.set_background(skymap.background())

    def set_background(self, p):
        if p:
            im = QImage(p).convertToFormat(QImage.Format_RGBA8888)
            w, h = im.width(), im.height()
            arr = np.frombuffer(im.constBits(), np.uint8).reshape(h, w, 4).copy()
            self.img.setImage(np.transpose(arr[::-1], (1, 0, 2)), autoLevels=False,
                              levels=(0, 255))
            self.img.setRect(QRectF(-180, -90, 360, 180))
            self.credit.setText(skymap.CREDIT)
            self._full_sky()

    def update_pointing(self, cfg, name="", t_unix=None):
        """Dish marker for cfg's pointing, at t_unix (a selected scan's time) or now."""
        pt = skymap.pointing(cfg, t_unix if t_unix else time.time())
        if not pt:
            self.cross.setData([], [])
            self.beam.setRect(0, 0, 0, 0)
            self.label.setText("")
            self._name = ""
            self.info.setText("Set the site location in Settings to see where the dish points.")
            return
        x, y = float(self._x(pt["ra_deg"])), pt["dec_deg"]
        bw = max(pt["beam_deg"], 2.0)
        wid = bw / max(math.cos(math.radians(y)), 0.2)
        self.beam.setRect(x - wid / 2, y - bw / 2, wid, bw)
        self.cross.setData([x], [y])
        self._name, self._at = name, (x, y, bw)
        self._place_label()
        parts = [time.strftime("scan %Y-%m-%d %H:%M UTC", time.gmtime(t_unix))] if t_unix else []
        parts += [f"Az {pt['az']:.1f}  El {pt['el']:.1f}",
                  f"RA {pt['ra_deg'] / 15:.2f} h  Dec {pt['dec_deg']:+.1f}",
                  f"Galactic l {pt['l']:.1f}  b {pt['b']:+.1f}",
                  f"LST {pt['lst_h']:.2f} h", f"beam {pt['beam_deg']:.1f} deg"]
        # a narrow box wraps the line between two of these, never inside one
        nb = "\u00a0"
        self.info.setText((nb * 4 + " ").join(q.replace(" ", nb) for q in parts))


IN_USE_TEXT = "In use by the node. Stop observing to check."


def _in_use(current_sdr, chosen):
    """True when a check would try to open the receiver this computer's node holds."""
    return bool(current_sdr) and chosen in ("auto", current_sdr)


def _auto_pick(names):
    """The receiver Auto takes from those plugged in: the node tries them in this order."""
    return next((n for n in sdr.detect() if n in names), None) or sdr.vendor_pick(names)


def _needs(name):
    """What a plugged in receiver still needs installed before it can be used, or ""."""
    cls = sdr.SOURCES[name]
    return "" if not issubclass(cls, sdr.VendorLib) or cls.available() else cls.install


def _seen(name):
    """A plugged in receiver as the connected line names it."""
    need = _needs(name)
    return sdr.SOURCES[name].label + (f" (needs {need} installed)" if need else "")


def _look_for_receivers(rates=True):
    """(receivers plugged in, the sample rates an Airspy or HydraSDR among them lists,
    the RTL-SDRs one by one, connected SDRPlay models)."""
    names = sdr.attached()
    own = sdr.airspy_rates() if rates and {"airspy", "hydrasdr"} & set(names) else []
    units = sdr.rtl_devices() if "rtlsdr" in names else []
    sp_models = sdr.sdrplay_models() if "sdrplay" in names else []
    return names, own, units, sp_models


PICK_SEP = "|"          # combo data of one receiver out of two alike: "rtlsdr|<-d value>"


def _pick(combo):
    """(receiver name, which one of several alike or "") of the chosen list entry."""
    name, _, device = str(combo.currentData() or "auto").partition(PICK_SEP)
    return name, device


def _add_pinned(combo, cfg):
    """Receiver list as saved: an RTL-SDR picked out of several gets its own entry, so
    it shows, and stays, before the receivers have been looked for."""
    device = str((cfg.get("advanced") or {}).get("device") or "").strip()
    at = combo.findData("rtlsdr")
    if not device or at < 0 or not combo.model().item(at).isEnabled():
        return
    combo.insertItem(at + 1, f"RTL-SDR ({device})", "rtlsdr" + PICK_SEP + device)
    if cfg.get("sdr") == "rtlsdr":
        combo.setCurrentIndex(at + 1)


def _add_units(combo, units):
    """With two or more RTL-SDRs plugged in, one entry for each under "RTL-SDR". Returns
    True when two of them cannot be told apart by serial."""
    at = combo.findData("rtlsdr")
    if len(units) < 2 or at < 0:
        return False
    choices = sdr.rtl_choices(units)
    serials = [s for _, s in units]
    saved = next((i for i in range(combo.count())
                  if str(combo.itemData(i)).startswith("rtlsdr" + PICK_SEP)), -1)
    saved_dev = str(combo.itemData(saved)).partition(PICK_SEP)[2] if saved >= 0 else ""
    combo.blockSignals(True)
    pos = at + 1
    for (index, serial), (label, device) in zip(units, choices, strict=True):
        same = saved >= 0 and saved_dev in (
            device, str(index), serial if serials.count(serial) == 1 else None)
        if same:
            combo.setItemText(saved, label)       # the saved one: keep what was saved
            pos = saved + 1
            saved = -1
        else:
            combo.insertItem(pos, label, "rtlsdr" + PICK_SEP + device)
            if saved >= 0 and pos <= saved:
                saved += 1
            pos += 1
    combo.blockSignals(False)
    return len(set(serials)) < len(serials)


SAME_SERIAL_TEXT = "The RTL-SDRs have the same serial: their numbers can swap when replugged."


def _rate_fits(cls, rate):
    """True for a saved sample rate this receiver can be asked for: none (its default),
    one it lists, or one set by hand inside its range."""
    rate = int(rate or 0)
    return not rate or not cls.rates or min(cls.rates) <= rate <= max(cls.rates)


class Settings(QDialog):
    """The few things a user sets. Everything else stays in the config file."""

    def __init__(self, cfg, parent=None, current_sdr=None):
        """current_sdr: the SDR this computer's node is using right now (None = not observing)."""
        super().__init__(parent)
        self.setWindowTitle("Settings (this computer's node)")
        self.cfg = json.loads(json.dumps({k: v for k, v in cfg.items() if not k.startswith("_")}))
        self.cfg["_path"] = cfg.get("_path")
        self.cfg["_state_dir_set"] = cfg.get("_state_dir_set")
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        form = QFormLayout(inner)
        form.setRowWrapPolicy(QFormLayout.DontWrapRows)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        scr = QApplication.primaryScreen()
        avail = scr.availableGeometry().height() if scr else 720
        self.resize(860, min(720, avail - 80))
        self.sdr = QComboBox()
        self.current_sdr = current_sdr if current_sdr in sdr.SOURCES else None
        self.auto_sdr = self.current_sdr     # the receiver Auto stands for, once known
        cur = (sdr.SOURCES[current_sdr].label if current_sdr in sdr.SOURCES
               else (current_sdr or "none"))
        self.sdr.addItem(f"Auto (first SDR found; current: {cur})", "auto")
        for name, label, ok, install in sdr.choices():
            self.sdr.addItem(label if ok else f"{label}  (not installed: {install})", name)
            if not ok:
                self.sdr.model().item(self.sdr.count() - 1).setEnabled(False)
        i = self.sdr.findData(cfg["sdr"])
        self.sdr.setCurrentIndex(i if i >= 0 else 0)
        _add_pinned(self.sdr, cfg)
        self._sdr_opened = self.sdr.currentData()
        row = QHBoxLayout()
        row.addWidget(self.sdr, 1)
        self.check = QPushButton("Check")
        self.check.clicked.connect(self.check_sdr)
        row.addWidget(self.check)
        form.addRow("Receiver (SDR):", row)
        self.sdr_result = QLabel("")
        self.sdr_result.setWordWrap(True)
        if current_sdr:
            self.sdr_result.setText(f"In use now by this computer's node: {cur}.")
        else:
            self.sdr_result.setText("Not observing. Looking for a connected receiver...")
            self._scan = Call(_look_for_receivers)
            self._scan.done.connect(self._scanned)
            self._scan.start()
        self.sdr_result.setStyleSheet("color: gray")
        form.addRow(self.sdr_result)
        self.freq = self._spin(0, 30000, cfg["center_mhz"], 4, " MHz")
        form.addRow("Centre frequency:", self.freq)
        self.fnote = QLabel("")
        self.fnote.setWordWrap(True)
        self.fnote.setStyleSheet("color: gray")
        form.addRow(self.fnote)
        self.rate = QComboBox()
        form.addRow("Bandwidth (sample rate):", self.rate)
        self.bias = QCheckBox("Bias tee: power the LNA through the coax")
        # unset: the box follows the chosen receiver until it is clicked
        self._bias_set = cfg["advanced"].get("bias_tee") is not None
        self.bias.setChecked(bool(cfg["advanced"].get("bias_tee")))
        self.bias.clicked.connect(lambda: setattr(self, "_bias_set", True))
        self.bias.setToolTip("Off if the LNA has its own supply or there is no LNA. "
                             "Takes effect when observing is next started.")
        form.addRow("", self.bias)
        self.gain_row = QHBoxLayout()
        self.gain_boxes = {}
        self.gain_for = None
        self.sp_models = []
        form.addRow("Receiver gain:", self.gain_row)
        self.sdr.currentIndexChanged.connect(self._fill_gains)
        self._fill_gains()
        self.sdr.currentIndexChanged.connect(self._fill_rates)
        self._fill_rates()
        self.fft = QComboBox()
        for p in (10, 12, 14, 16, 18, 19, 20, 21, 22):
            tag = "  (recommended)" if p == 20 else ("  (hydrogen line only)" if p < 18 else "")
            self.fft.addItem(f"2^{p}{tag}", 1 << p)
        n_now = int(cfg["advanced"]["n_chan"])
        if self.fft.findData(n_now) < 0 and n_now > 0:
            self.fft.addItem(f"{n_now}", n_now)      # set by hand in the config file: keep it
        i = self.fft.findData(n_now)
        self.fft.setCurrentIndex(i if i >= 0 else self.fft.findData(1 << 20))
        row = QHBoxLayout()
        row.addWidget(self.fft, 1)
        self.fft_info = QLabel("")
        self.fft_info.setWordWrap(True)
        row.addWidget(self.fft_info, 1)
        form.addRow("Narrowband resolution (FFT size):", row)
        self.fft.currentIndexChanged.connect(self._fft_info)
        self.rate.currentIndexChanged.connect(self._fft_info)
        self._fft_info()
        d = cfg["dish"]
        self.az = self._spin(0, 360, d["az"], 1, " deg")
        self.el = self._spin(0, 90, d["el"], 1, " deg")
        self.dia = self._spin(0.1, 100, d.get("diameter_m", 1.0), 2, " m")
        self.az.setToolTip("Compass bearing the dish faces: 0 north, 90 east, 180 south, 270 west")
        self.el.setToolTip("0 is the horizon, 90 is straight up")
        form.addRow("Dish azimuth (0 = north):", self.az)
        form.addRow("Dish elevation (90 = straight up):", self.el)
        form.addRow("Dish diameter:", self.dia)
        self.rot = QLineEdit(d.get("rotator", ""))
        self.rot.setPlaceholderText("blank = fixed dish")
        self.rot.setToolTip("Hamlib rotctld address, host:port (port 4533 if omitted). Works with "
                            "rotctld in front of any supported rotator, or the Aquila dish bridge. "
                            "Azimuth and elevation above are then read live and ignored here.")
        form.addRow("Rotator (rotctld host:port):", self.rot)
        rnote = QLabel("With a rotator set, the dish pointing comes from it live.")
        rnote.setStyleSheet("color: gray")
        form.addRow(rnote)

        def _rot_toggle():
            fixed = not self.rot.text().strip()
            self.az.setEnabled(fixed)
            self.el.setEnabled(fixed)
        self.rot.textChanged.connect(_rot_toggle)
        _rot_toggle()
        site = cfg.get("site") or {}
        self.lat = self._spin(-90, 90, site.get("lat") or 0.0, 4, " deg")
        self.lon = self._spin(-180, 180, site.get("lon") or 0.0, 4, " deg")
        self.alt = self._spin(-500, 9000, site.get("alt") or 0.0, 0, " m")
        self.lat.setToolTip("Decimal degrees, north positive, e.g. 30.6400")
        self.lon.setToolTip("Decimal degrees, east positive, e.g. 76.8200")
        form.addRow("Site latitude (north +):", self.lat)
        form.addRow("Site longitude (east +):", self.lon)
        form.addRow("Site altitude:", self.alt)
        note = QLabel("Latitude and longitude in decimal degrees, as a phone map app shows them. "
                      "Leave both at 0 to skip. Used only for the sky map and velocity axes; "
                      "kept in the config file on this computer, never sent anywhere.")
        note.setWordWrap(True)
        form.addRow(note)
        row = QHBoxLayout()
        self.folder = QLineEdit(cfg["state_dir"])
        self.folder.setReadOnly(True)
        row.addWidget(self.folder, 1)
        self.folder.textChanged.connect(lambda *_: self._full_info())
        b = QPushButton("Browse...")
        b.clicked.connect(self.pick_folder)
        row.addWidget(b)
        form.addRow("Data folder:", row)
        self.share = QCheckBox("Let other computers on this network see this node")
        self.share.setChecked(cfg["advanced"].get("api_bind", "127.0.0.1") not in
                              ("127.0.0.1", "localhost", "::1"))
        self._share_opened = self.share.isChecked()
        form.addRow("Network:", self.share)
        port = cfg["advanced"].get("api_port", 8090)
        shnote = QLabel(f"On the other computer add http://{_lan_ip()}:{port} as a node. Takes "
                        "effect the next time observing starts. Windows asks once whether to "
                        "allow the app on the network: allow it on private networks.")
        shnote.setWordWrap(True)
        shnote.setStyleSheet("color: gray")
        form.addRow(shnote)
        self.auto_login = QCheckBox("Open this app when I log in to the computer")
        self.auto_login.setChecked(autostart.enabled())
        self.auto_obs = QCheckBox("Start observing as soon as the app opens")
        self.auto_obs.setChecked(bool((cfg.get("app") or {}).get("observe_on_open")))
        self.narrow = QCheckBox("Narrowband search as well as the hydrogen line")
        self.narrow.setChecked((cfg.get("app") or {}).get("narrowband", True))
        self.narrow.setToolTip("Off: the app observes the hydrogen line only and the search "
                               "tabs are hidden. Change it any time.")
        self.narrow.toggled.connect(self._mode_changed)
        form.addRow("Observe:", self.narrow)
        form.addRow("Startup:", self.auto_login)
        form.addRow("", self.auto_obs)
        snote = QLabel("Tick both and a node comes back by itself after a power cut, once "
                       "the computer is set to power on with mains and to log in "
                       "automatically.")
        snote.setWordWrap(True)
        snote.setStyleSheet("color: gray")
        form.addRow(snote)
        hl = cfg.get("hline") or {}
        self.med_n = QSpinBox()
        self.med_n.setRange(0, 201)
        self.med_n.setSpecialValueText("Auto (about 5 km/s)")
        self.med_n.setSuffix(" channels")
        self.med_n.setValue(int(hl.get("n") or 0))
        self.med_n.setToolTip("Smooths the hydrogen line spectrum in dB and the peak read "
                              "from it. Wider hides more noise but flattens a narrow line.")
        self.med_m = QSpinBox()
        self.med_m.setRange(0, 999)
        self.med_m.setSpecialValueText("Off")
        self.med_m.setSuffix(" samples")
        self.med_m.setValue(int(hl.get("m", 35)))
        self.med_m.setToolTip("Smooths the power against time panel of the uncalibrated plot.")
        row = QHBoxLayout()
        row.addWidget(QLabel("frequency n"))
        row.addWidget(self.med_n)
        row.addSpacing(12)
        row.addWidget(QLabel("time m"))
        row.addWidget(self.med_m)
        row.addStretch(1)
        form.addRow("Median filter:", row)
        self.plot_smooth = QCheckBox("Smooth the hydrogen line plot")
        self.plot_smooth.setChecked(bool(hl.get("plot_smooth", True)))
        self.plot_smooth.setToolTip("Only changes how the line is drawn. "
                                    "The measured peak stays the same.")
        form.addRow("", self.plot_smooth)
        self.blank = QCheckBox("Heavy interference: ignore pulsed signals in hydrogen scans")
        self.blank.setChecked(bool(hl.get("blank_pulses", False)))
        self.blank.setToolTip("Turn on if the hydrogen baseline is bent or the line is lost "
                              "to a strong pulsed signal at your site. Scans then use only "
                              "the gaps between pulses. Lower the gain as well, at full "
                              "gain the line can be lost.")
        form.addRow("", self.blank)
        sv = cfg.get("save") or {}
        self.s_csv = QCheckBox("Hit and scan tables (CSV)")
        self.s_csv.setChecked(sv.get("csv", True))
        self.s_plots = QCheckBox("Plots (block images and virgo hydrogen line plots)")
        self.s_plots.setChecked(sv.get("plots", True))
        self.s_spectra = QCheckBox("Spectra (virgo scan files and hit snippets)")
        self.s_spectra.setChecked(sv.get("spectra", True))
        self.s_raw = QCheckBox("Raw IQ samples for every search block")
        self.s_raw.setChecked(sv.get("raw_iq", False))
        form.addRow("Save:", self.s_csv)
        form.addRow("", self.s_plots)
        form.addRow("", self.s_spectra)
        form.addRow("", self.s_raw)
        self.s_full = QCheckBox("Full resolution waterfall of every search block")
        self.s_full.setChecked(bool(sv.get("full_spectra", False)))
        self.s_full.setToolTip("Keeps each block as the search saw it, so it can be "
                               "analysed again later. The oldest are deleted first.")
        self.full_days = QSpinBox()
        self.full_days.setRange(1, 365)
        self.full_days.setValue(int(sv.get("full_days", 10) or 10))
        self.full_days.setSuffix(" days")
        self.full_info = QLabel("")
        self.full_info.setStyleSheet("color: gray")
        full_row = QHBoxLayout()
        full_row.addSpacing(22)
        full_row.addWidget(QLabel("Keep for"))
        full_row.addWidget(self.full_days)
        full_row.addSpacing(8)
        full_row.addWidget(self.full_info, 1)
        self.s_full.toggled.connect(self._full_info)
        self.full_days.valueChanged.connect(self._full_info)
        self.fft.currentIndexChanged.connect(self._full_info)
        self.rate.currentIndexChanged.connect(self._full_info)
        self.freq.valueChanged.connect(self._full_info)
        self._mode_changed()
        warn = QLabel("Raw IQ is 1.5 GB per block at 2.5 Msps and 6 GB at 10 Msps, so 35 to "
                      "140 GB an hour. Unless the data folder is on a drive with terabytes "
                      "free, it will fill in hours. Raw files are never deleted by the app; "
                      "a block is skipped when the drive cannot hold it.")
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #a00000;")
        form.addRow(warn)
        form.addRow("", self.s_full)
        form.addRow("", full_row)
        scope = QLabel("Everything on this page is for this computer's own node only. "
                       "A remote node is set up on its own computer; nothing here is sent "
                       "to it or changes it.")
        scope.setWordWrap(True)
        scope.setStyleSheet("color: gray")
        form.addRow(scope)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        outer.addWidget(bb)

    def _mode_changed(self, *_):
        """What only the search uses is greyed out without it: a hydrogen line scan tunes
        itself to the line and keeps no raw samples."""
        on = self.narrow.isChecked()
        self.freq.setEnabled(on)
        self.fft.setEnabled(on)
        self.s_raw.setEnabled(on)
        self.s_full.setEnabled(on)
        self._fft_info()
        self._full_info()
        self.fnote.setText(
            "Only for a search away from the hydrogen line. With the line in the band "
            "the receiver tunes itself to it." if on else
            "Not used: a hydrogen line scan tunes itself to the line.")

    def _scanned(self, names):
        """The USB scan is back: say what is connected, and show that receiver's gain
        stages and rates under Auto, since that is the one the node will use."""
        units, sp_models = [], []
        if isinstance(names, tuple):
            names, self.dev_rates, units, *rest = names  # the rates an Airspy lists for itself
            sp_models = rest[0] if rest else []
        names = [] if isinstance(names, Exception) else [n for n in names if n in sdr.SOURCES]
        self.plugged = names
        self.sp_models = sp_models
        self.sdr_result.setText(
            "Not observing. Connected: " + ", ".join(_seen(n) for n in names)
            if names else "Not observing. No receiver connected.")
        if _add_units(self.sdr, units):
            self.sdr_result.setText(self.sdr_result.text() + ". " + SAME_SERIAL_TEXT)
        first = _auto_pick(names)
        if first and self.auto_sdr is None:
            self.auto_sdr = first
            self._fill_gains()
        self._fill_rates()
        self.gain_for = None
        self._fill_gains()

    def check_sdr(self):
        if _in_use(self.current_sdr, _pick(self.sdr)[0]):
            self.sdr_result.setText(IN_USE_TEXT)
            self.sdr_result.setStyleSheet("")
            return
        self.check.setEnabled(False)
        self.sdr_result.setText("Opening the SDR...")
        cfg = {k: v for k, v in self.apply().items() if not k.startswith("_")}
        self._probe = Probe(cfg)
        self._probe.done.connect(self._probe_done)
        self._probe.start()

    def _probe_done(self, res):
        ok, msg = res
        self.sdr_result.setText(msg)
        self.sdr_result.setStyleSheet("" if ok else "color: #a00000;")
        self.check.setEnabled(True)
        pass

    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Data folder", self.folder.text())
        if d:
            self.folder.setText(d)
            self._folder_set = True

    def _sdr_class(self):
        """The receiver the page is showing. Auto is the one in use or plugged in; with
        neither known, the first one this computer has the software for."""
        name = _pick(self.sdr)[0]
        if name not in sdr.SOURCES:
            name = self.auto_sdr or (sdr.detect() or ["airspy"])[0]
        return sdr.SOURCES[name]

    def _fill_gains(self):
        """One box per gain stage of the chosen receiver, opening at the saved values."""
        cls = self._sdr_class()
        if cls is self.gain_for:
            return
        self.gain_for = cls
        if not self._bias_set:
            self.bias.setChecked(cls.bias_default)
        while self.gain_row.count():
            w = self.gain_row.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        now = cls.gains_from(self.cfg["advanced"].get("gain", "preset"))
        self.gain_boxes = {}
        for key, label, low, high, step in cls.gain_controls:
            if cls.name == "sdrplay" and key == "lna" and "RSP1B" in getattr(self, "sp_models", ()):
                high = 7
            box = QDoubleSpinBox()
            box.setDecimals(1 if step < 1 else 0)
            box.setRange(low, high)
            box.setSingleStep(step)
            box.setValue(min(now[key], high))
            box.setToolTip(getattr(cls, "gain_tip", "") or
                           "Highest is the default. Lower it if a strong signal overdrives "
                           "the receiver. Takes effect when observing is next started.")
            self.gain_row.addWidget(QLabel(label))
            self.gain_row.addWidget(box)
            self.gain_boxes[key] = box
        self.gain_row.addStretch(1)
        self.gain_opened = self._box_values()

    def _box_values(self):
        return {k: (b.value() if b.decimals() else int(b.value()))
                for k, b in self.gain_boxes.items()}

    def _gain_values(self):
        """What goes in the config: 'preset' while every stage is at the default. Boxes
        left alone change nothing, so gains saved for another receiver stay saved."""
        cls = self.gain_for
        vals = self._box_values()
        if vals == self.gain_opened:
            return self.cfg["advanced"].get("gain", "preset")
        return "preset" if vals == cls.preset else dict(vals, **{"for": cls.name})

    def _device_rates(self, cls):
        """The rates the plugged in receiver lists for itself, when it is the kind shown
        and could be asked: an Airspy Mini and an R2 do not take the same ones."""
        if cls.name in ("airspy", "hydrasdr") and cls.name in getattr(self, "plugged", ()):
            return list(getattr(self, "dev_rates", None) or ())
        return []

    def _fill_rates(self):
        cls = self._sdr_class()
        cur = int(self.cfg.get("sample_rate") or 0)
        self.rate.blockSignals(True)
        self.rate.clear()
        own = self._device_rates(cls)
        default = sdr.nearest_rate(cls.default_rate, own)
        self.rate.addItem(f"Device default ({default / 1e6:g} Msps)", 0)
        rates = own or list(cls.rates)
        if (cur and cur not in rates and self.sdr.currentData() == self._sdr_opened
                and _rate_fits(cls, cur)):
            rates = sorted(rates + [cur])        # set by hand in the config file: keep it
        for r in rates:
            self.rate.addItem(f"{r / 1e6:g} Msps", r)
        i = self.rate.findData(cur)
        self.rate.setCurrentIndex(i if i >= 0 else 0)
        self.rate.blockSignals(False)
        if hasattr(self, "fft_info"):
            self._fft_info()

    def _fft_info(self):
        n = int(self.fft.currentData())
        cls = self._sdr_class()
        rate = float(self.rate.currentData()
                     or sdr.nearest_rate(cls.default_rate, self._device_rates(cls)))
        adv = self.cfg["advanced"]
        chan = rate / n
        block = float(adv["dwell_s"]) - float(adv["settle_skip_s"])
        narrow = getattr(self, "narrow", None)
        if narrow is not None and not narrow.isChecked():
            self.fft_info.setText("Not used without the narrowband search.")
        elif n < int(adv.get("seti_min_chan") or MIN_SETI_CHANNELS):
            self.fft_info.setText(f"{chan:.0f} Hz channels. Too coarse for the narrowband search, "
                                  "so only the hydrogen line runs.")
        else:
            self.fft_info.setText(f"{chan:.2f} Hz channels, drift step {chan / block:.3f} Hz/s. "
                                  "Narrowband search and hydrogen line both run.")

    def full_gb(self):
        """(GB the full resolution waterfalls take for the days asked, whether that is
        measured). Measured: blocks a day as this node has been making them. Otherwise as
        many blocks as fit in a day, which no computer reaches, so the most it can be."""
        from .hline import fs_search_blocks
        from .store import blocks_per_day, full_block_bytes
        adv = self.cfg["advanced"]
        n = int(self.fft.currentData())
        a_day = None
        if n == int(adv["n_chan"]):
            a_day = blocks_per_day(os.path.join(self.folder.text(), "blocks.csv"))
        measured = bool(a_day)
        if not measured:
            cls = self._sdr_class()
            rate = float(self.rate.currentData()
                         or sdr.nearest_rate(cls.default_rate, self._device_rates(cls)))
            k = fs_search_blocks({"center_mhz": self.freq.value(),
                                  "hline": self.cfg.get("hline")}, rate)
            a_day = 86400.0 / float(adv["dwell_s"]) * (k / (k + 1.0) if k else 1.0)
        gb = full_block_bytes(adv["rows"], n) * a_day * self.full_days.value() / 1e9
        return gb, measured

    def _full_info(self, *_):
        if not hasattr(self, "full_info"):
            return
        self.full_days.setEnabled(self.s_full.isChecked() and self.s_full.isEnabled())
        gb, measured = self.full_gb()
        if gb >= 1000:
            size = f"{gb / 1000:.1f} TB"
        else:
            size = f"{gb:.0f} GB" if gb >= 10 else f"{gb:.1f} GB"
        text = ("about " if measured else "up to ") + size
        try:
            free = shutil.disk_usage(self.folder.text()).free / 1e9
        except OSError:
            free = None
        if free is not None and gb > free:
            text += f", the drive has {free:.0f} GB free"
        self.full_info.setText(text)

    @staticmethod
    def _spin(lo, hi, val, dec, suffix):
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(dec)
        s.setValue(float(val))
        s.setSuffix(suffix)
        return s

    def apply(self):
        c = json.loads(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        c["_path"] = self.cfg.get("_path")
        c["_state_dir_set"] = self.cfg.get("_state_dir_set")
        c["sdr"], device = _pick(self.sdr)
        if c["sdr"] == "rtlsdr":
            c["advanced"]["device"] = device     # plain "RTL-SDR": the first one found
        if getattr(self, "_folder_set", False):
            c["state_dir"] = self.folder.text()
            c["_state_dir_set"] = True
        c["save"] = dict(c.get("save") or {},      # what Settings does not show is kept
                         csv=self.s_csv.isChecked(), plots=self.s_plots.isChecked(),
                         spectra=self.s_spectra.isChecked(), raw_iq=self.s_raw.isChecked(),
                         full_spectra=self.s_full.isChecked(),
                         full_days=self.full_days.value())
        c["app"] = dict(c.get("app") or {}, observe_on_open=self.auto_obs.isChecked(),
                        narrowband=self.narrow.isChecked())
        c["hline"] = dict(c.get("hline") or {}, n=self.med_n.value(), m=self.med_m.value(),
                         plot_smooth=self.plot_smooth.isChecked(),
                         blank_pulses=self.blank.isChecked())
        c["_autostart"] = self.auto_login.isChecked()
        c["center_mhz"] = self.freq.value()
        c["sample_rate"] = int(self.rate.currentData() or 0)
        c["advanced"]["n_chan"] = int(self.fft.currentData())
        if self.share.isChecked() != self._share_opened:    # else an address set by hand stays
            c["advanced"]["api_bind"] = "0.0.0.0" if self.share.isChecked() else "127.0.0.1"
        c["advanced"]["bias_tee"] = self.bias.isChecked() if self._bias_set else None
        c["advanced"]["gain"] = self._gain_values()
        c["dish"].update({"rotator": self.rot.text().strip(),
                          "az": self.az.value(), "el": self.el.value(),
                          "diameter_m": self.dia.value()})
        if self.lat.value() == 0.0 and self.lon.value() == 0.0:
            c["site"] = {"lat": None, "lon": None, "alt": 0}
        else:
            c["site"] = {"lat": self.lat.value(), "lon": self.lon.value(),
                         "alt": self.alt.value()}
        return c


class QuickSetup(QDialog):
    """The one page a new user needs: what this computer observes with and where the dish
    points, every field already filled with what the app will use. Settings has the rest."""

    def __init__(self, cfg, parent=None, current_sdr=None):
        """current_sdr: the SDR this computer's node is using right now (None = not observing)."""
        super().__init__(parent)
        self.setWindowTitle("Quick setup (this computer's node)")
        self.cfg = cfg
        self.current_sdr = current_sdr if current_sdr in sdr.SOURCES else None
        self.auto_sdr = self.current_sdr
        outer = QVBoxLayout(self)
        intro = QLabel("Receiver and dish for this computer's node.")
        outer.addWidget(intro)
        form = QFormLayout()
        outer.addLayout(form)
        self.name = QLineEdit(cfg.get("name") or "my-dish")
        self.name.setToolTip("Shown as the node's name in this app and to other computers")
        form.addRow("Node name:", self.name)
        self.sdr = QComboBox()
        found = sdr.detect()
        self.sdr.addItem("Auto detect  (detecting...)", "auto")
        for name, label, ok, install in sdr.choices():
            self.sdr.addItem(label if ok else f"{label}  (not installed: {install})", name)
            if not ok:
                self.sdr.model().item(self.sdr.count() - 1).setEnabled(False)
        want = cfg.get("sdr") if cfg.get("sdr") in found + list(sdr.NOT_AUTO) else "auto"
        self.sdr.setCurrentIndex(max(self.sdr.findData(want), 0))
        _add_pinned(self.sdr, dict(cfg, sdr=want))
        row = QHBoxLayout()
        row.addWidget(self.sdr, 1)
        self.check = QPushButton("Check")
        self.check.clicked.connect(self.check_sdr)
        row.addWidget(self.check)
        form.addRow("Receiver (SDR):", row)
        self.sdr_result = QLabel("Looking for a connected receiver...")
        self.sdr_result.setWordWrap(True)
        self.sdr_result.setStyleSheet("color: gray")
        form.addRow(self.sdr_result)
        self._scan = Call(lambda: _look_for_receivers(rates=False))
        self._scan.done.connect(lambda names, found=found: self._scanned(names, found))
        self._scan.start()
        self.mode = QComboBox()
        self.mode.addItem("Hydrogen line only", False)
        self.mode.addItem("Hydrogen line and narrowband search", True)
        self.mode.setCurrentIndex(1 if (cfg.get("app") or {}).get("narrowband", True) else 0)
        self.mode.setToolTip("The narrowband search looks for drifting signals across the "
                             "band in the same observation. Can be turned on or off later "
                             "in Settings.")
        form.addRow("Observe:", self.mode)
        self.freq = Settings._spin(0, 30000, cfg["center_mhz"], 4, " MHz")
        self.freq.setToolTip("Only for a search away from the hydrogen line. With the line "
                             "in the band the receiver tunes itself to it.")
        form.addRow("Centre frequency:", self.freq)
        # a hydrogen line scan tunes itself: the field is the search's alone
        self.mode.currentIndexChanged.connect(
            lambda *_: self.freq.setEnabled(bool(self.mode.currentData())))
        self.freq.setEnabled(bool(self.mode.currentData()))
        d = cfg["dish"]
        self.az = Settings._spin(0, 360, d["az"], 1, " deg")
        self.el = Settings._spin(0, 90, d["el"], 1, " deg")
        self.dia = Settings._spin(0.1, 100, d.get("diameter_m", 1.0), 2, " m")
        self.az.setToolTip("Compass bearing the dish faces: 0 north, 90 east, 180 south, 270 west")
        self.el.setToolTip("0 is the horizon, 90 is straight up")
        form.addRow("Dish azimuth (0 = north):", self.az)
        form.addRow("Dish elevation (90 = straight up):", self.el)
        form.addRow("Dish diameter:", self.dia)
        site = cfg.get("site") or {}
        self.lat = Settings._spin(-90, 90, site.get("lat") or 0.0, 4, " deg")
        self.lon = Settings._spin(-180, 180, site.get("lon") or 0.0, 4, " deg")
        form.addRow("Site latitude (north +):", self.lat)
        form.addRow("Site longitude (east +):", self.lon)
        snote = QLabel("Decimal degrees. Leave at 0 to skip the sky map.")
        snote.setStyleSheet("color: gray")
        form.addRow(snote)
        folder = QLabel(cfg["state_dir"])
        folder.setWordWrap(True)
        form.addRow("Data folder:", folder)
        adv = cfg["advanced"]
        rate = int(cfg.get("sample_rate") or 0)
        self._rest_text = (
            f"Sample rate: {f'{rate / 1e6:g} Msps' if rate else 'receiver default'}."
            f"   Channels: "
            f"2^{int(adv['n_chan']).bit_length() - 1}.   Block: {adv['dwell_s']} s.   "
            "Bias tee: {}.   Change these in Settings.")
        self.rest = QLabel()
        self.rest.setWordWrap(True)
        self.rest.setStyleSheet("color: gray")
        outer.addWidget(self.rest)
        self.sdr.currentIndexChanged.connect(self._show_rest)
        self._show_rest()
        row = QHBoxLayout()
        more = QPushButton("All settings...")
        more.clicked.connect(lambda: self.done(2))
        row.addWidget(more)
        row.addStretch(1)
        save = QPushButton("Save")
        save.setDefault(True)
        save.clicked.connect(self.accept)
        row.addWidget(save)
        outer.addLayout(row)
        self.resize(640, self.sizeHint().height())

    def _show_rest(self, *_):
        """The fixed settings line. The bias tee is the chosen receiver's while unset."""
        cls = sdr.SOURCES.get(_pick(self.sdr)[0]) or sdr.SOURCES.get(self.auto_sdr)
        on = (cls or sdr.Source).bias_on(self.cfg["advanced"])
        self.rest.setText(self._rest_text.format("on" if on else "off"))

    def _scanned(self, names, found):
        units = []
        if isinstance(names, tuple):
            names, _, units, *_ = names
        if isinstance(names, Exception):
            names = []
        names = [n for n in names if n in sdr.SOURCES]
        same_serial = _add_units(self.sdr, units)
        self.auto_sdr = self.auto_sdr or _auto_pick(names)
        self._show_rest()
        labels = [_seen(n) for n in names]
        ready = [sdr.SOURCES[n].label for n in names if not _needs(n)]
        self.sdr.setItemText(0, "Auto detect  (now: "
                             + (ready[0] if ready else "none detected") + ")")
        if labels:
            self.sdr_result.setText("Connected: " + ", ".join(labels)
                                    + (". " + SAME_SERIAL_TEXT if same_serial else ""))
        elif found:
            self.sdr_result.setText("No receiver connected. Software installed for: "
                                    + ", ".join(sdr.SOURCES[n].label for n in found))
        else:
            self.sdr_result.setText("No receiver connected and no SDR software installed. "
                                    "The synthetic source runs without hardware.")

    def check_sdr(self):
        if _in_use(self.current_sdr, _pick(self.sdr)[0]):
            self.sdr_result.setText(IN_USE_TEXT)
            self.sdr_result.setStyleSheet("")
            return
        self.check.setEnabled(False)
        self.sdr_result.setText("Opening the SDR...")
        self.sdr_result.setStyleSheet("")
        self._probe = Probe({k: v for k, v in self.apply().items() if not k.startswith("_")})
        self._probe.done.connect(self._probe_done)
        self._probe.start()

    def _probe_done(self, res):
        ok, msg = res
        self.sdr_result.setText(msg)
        self.sdr_result.setStyleSheet("" if ok else "color: #a00000;")
        self.check.setEnabled(True)

    def apply(self):
        c = json.loads(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        c["_path"] = self.cfg.get("_path")
        c["_state_dir_set"] = self.cfg.get("_state_dir_set")
        if self.name.text().strip() != c.get("name"):
            config.rename(c, self.name.text())       # it names the data folder
        c["sdr"], device = _pick(self.sdr)
        if c["sdr"] == "rtlsdr":
            c["advanced"]["device"] = device     # plain "RTL-SDR": the first one found
        cls = sdr.SOURCES.get(c["sdr"]) or sdr.SOURCES.get(self.auto_sdr)
        if cls and c["sdr"] != self.cfg.get("sdr") and not _rate_fits(cls, c.get("sample_rate")):
            c["sample_rate"] = 0                     # the last receiver's rate: this one lacks it
        c["app"] = dict(c.get("app") or {}, narrowband=bool(self.mode.currentData()))
        c["center_mhz"] = self.freq.value()
        c["dish"].update({"az": self.az.value(), "el": self.el.value(),
                          "diameter_m": self.dia.value()})
        if self.lat.value() == 0.0 and self.lon.value() == 0.0:
            c["site"] = {"lat": None, "lon": None, "alt": 0}
        else:
            c["site"] = {"lat": self.lat.value(), "lon": self.lon.value(),
                         "alt": (c.get("site") or {}).get("alt") or 0}
        return c


STOP_WAIT_S = 30        # an observer not gone this long after a stop is ended


EDITION = "New Year 2027 edition"


def window_title(now=None):
    """The greeting goes by itself at the end of January; About keeps the edition's name."""
    t = time.localtime(now)
    year = t.tm_year + (t.tm_mon == 12)
    greet = "    Happy New Year 2027!" if year == 2027 and t.tm_mon in (12, 1) else ""
    return "Aquila Radio Astronomy" + greet


class Main(QMainWindow):
    def __init__(self, cfg_path=None):
        super().__init__()
        self.cfg_path = cfg_path
        self.cfg = config.load(cfg_path)
        self.setWindowTitle(window_title())
        self.resize(1200, 820)
        self.proc = None
        self.nodes = [Node(self.cfg["name"] + " (this computer)", self.cfg["state_dir"])]
        for r in self.cfg.get("remote_nodes") or []:          # remembered from earlier sessions
            if isinstance(r, dict) and r.get("url"):
                self.nodes.append(Node(r.get("name") or r["url"], r["url"].rstrip("/"),
                                       r.get("token", "")))
        self._menus()
        self._body()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(3000)
        self.refresh()
        if not os.path.exists(self.cfg.get("_path") or ""):
            QTimer.singleShot(300, self.first_run)
        elif (self.cfg.get("app") or {}).get("observe_on_open"):
            QTimer.singleShot(3000, self._observe_on_open)
        if snap_usb_blocked():
            QTimer.singleShot(600, self.snap_usb_dialog)

    def snap_usb_dialog(self):
        """The snap cannot open a receiver until the user connects raw-usb. The
        sandbox does not let the app do it, and the App Center has no switch for
        it, so the one route is a command: show it, say why, offer the deb."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices, QGuiApplication
        cmd = f"sudo snap connect {os.environ.get('SNAP_NAME', 'aquila-radio-astronomy')}:raw-usb"
        box = QMessageBox(self)
        box.setWindowTitle("Receiver access")
        box.setIcon(QMessageBox.Information)
        box.setText("One command is needed before the first observation.")
        box.setTextFormat(Qt.RichText)
        box.setInformativeText(
            "<p>A snap cannot open USB devices until you allow it once. Open a terminal "
            "(Ctrl+Alt+T), paste this line and enter your password:</p>"
            "<pre style='background:#111; color:#eee; padding:10px; font-size:11pt'>"
            f"{cmd}</pre>"
            "<p>Then press Start observing.</p>"
            "<p>If you would rather not run it, install the .deb from GitHub instead. "
            "It needs no permission.</p>")
        b_copy = box.addButton("Copy command", QMessageBox.AcceptRole)
        b_deb = box.addButton("Get the .deb instead", QMessageBox.ActionRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is b_copy:
            QGuiApplication.clipboard().setText(cmd)
            self.sb.showMessage("Command copied, paste it into a terminal", 10000)
        elif box.clickedButton() is b_deb:
            QDesktopServices.openUrl(
                QUrl("https://github.com/ayushman-t/aquila-radio-astronomy/releases/latest"))

    def _observe_on_open(self):
        if self.proc is not None and self.proc.state() != QProcess.NotRunning:
            return
        other = lock.holder(self.cfg["state_dir"])
        if other:
            # a service or an earlier copy of the app is observing already: leave it
            self.sb.showMessage(f"Not started: the data folder is in use (pid {other})", 15000)
            return
        self.start("run" if self.narrowband() else "hline")

    def first_run(self):
        self.quick_setup()

    def quick_setup(self):
        self.cfg = config.load(self.cfg_path)
        dlg = QuickSetup(self.cfg, self, self._local_sdr())
        r = dlg.exec()
        self._retire_dialog(dlg)
        if r == QDialog.Accepted:
            self._save_cfg(dlg.apply())
            if (self.cfg.get("app") or {}).get("observe_on_open"):
                QTimer.singleShot(1500, self._observe_on_open)
        elif r == 2:
            self.settings()

    def _save_cfg(self, cfg):
        """Write cfg and bring the window in line with it (name, folder, running child)."""
        config.save(cfg, self.cfg_path)
        self.cfg = config.load(self.cfg_path)     # state_dir follows the name until set by hand
        self.nodes[0] = Node(self.cfg["name"] + " (this computer)", self.cfg["state_dir"])
        self._fill_nodes()
        self._apply_mode()
        self._live_sync()
        if self.proc is not None and self.proc.state() != QProcess.NotRunning:
            QMessageBox.information(
                self, "Settings", "Dish pointing and site apply from the next block. "
                "SDR, frequency, sample rate and FFT apply at the next Start.")
        self.refresh(force=True)

    def _menus(self):
        m = self.menuBar()
        q = m.addMenu("&Quick setup")
        q.addAction(self._act("Quick setup...", self.quick_setup))
        f = m.addMenu("&File")
        f.addAction(self._act("Connect to node...", self.connect_node))
        self.recent_menu = f.addMenu("Recent nodes")
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        f.addAction(self._act("Forget this node", self.forget_node))
        f.addAction(self._act("Open data folder", self.open_folder))
        f.addSeparator()
        f.addAction(self._act("Quit", self.close, "Ctrl+Q"))
        o = m.addMenu("&Observe")
        self.a_seti = self._act("Start observing", lambda: self.start("run"))
        self.a_hline = self._act("Start hydrogen line only", lambda: self.start("hline"))
        self.a_stop = self._act("Stop", lambda: self.stop())
        for a in (self.a_seti, self.a_hline, self.a_stop):
            o.addAction(a)
        st = m.addMenu("&Settings")
        st.addAction(self._act("Settings...", self.settings, "Ctrl+,"))
        h = m.addMenu("&Help")
        h.addAction(self._act("About", self.about))
        tb = self.addToolBar("Main")
        tb.setMovable(False)
        tb.addWidget(QLabel(" Node: "))
        self.node_box = QComboBox()
        self.node_box.currentIndexChanged.connect(self._node_changed)
        tb.addWidget(self.node_box)
        tb.addSeparator()
        for a in (self.a_seti, self.a_hline, self.a_stop):
            tb.addAction(a)
        self._fill_nodes()
        last = self.cfg.get("last_node") or ""
        for k, n in enumerate(self.nodes):
            if n.remote and n.base == last:
                self.node_box.blockSignals(True)
                self.node_box.setCurrentIndex(k)
                self.node_box.blockSignals(False)

    def _act(self, text, fn, shortcut=None):
        a = QAction(text, self)
        a.triggered.connect(fn)
        if shortcut:
            a.setShortcut(shortcut)
        return a

    def _node_changed(self):
        self._hl_opened = None
        self._sv_selected = None
        self._sv_rows = None
        self._last_idx = None
        n = self.node()
        self._force = True
        self._hl_selected = None
        self._hl_rows = None
        self._c_rows = None
        self._wf_ts = None
        if hasattr(self, "sb_label"):
            self.sb_label.setText(f"{n.name}    loading")
            self._clear_panels()
        want = n.base if n.remote else ""
        if self.cfg.get("last_node", "") != want:
            with contextlib.suppress(Exception):
                cfg = config.load(self.cfg_path)
                cfg["last_node"] = want
                config.save(cfg, self.cfg_path)
                self.cfg["last_node"] = want
        self._live_sync()
        self.refresh()

    def _clear_panels(self):
        """Blank every pane so the previous node's data is not mistaken for this one's."""
        self._wf_ts = None
        self.wf_img.clear()
        self.sp_curve.setData([], [])
        self.wf_plot.setTitle("Waterfall (loading)")
        self.sp_plot.setTitle("Spectrum (loading)")
        self._lsr_key = None
        for pane in (self.hl_cal, self.hl_raw, self.map_pane, self.lsr_pane, self.stack_pane,
                     self.sv_block_pane, self.c_thumb):
            pane.set_data(None)
            pane.setText("Loading...")
        self.hl_day.set_rows(None)
        for label, btn in ((self.sv_banner, self.sv_live), (self.hl_banner, self.hl_live)):
            self._set_live(label, btn, True)
        for m in (self.hl_model, self.sv_model, self.c_model):
            m.removeRows(0, m.rowCount())
        for k in self.st:
            self.st[k].setText("-")

    def _fill_nodes(self):
        keep = self.node_box.currentText() if self.node_box.count() else ""
        self.node_box.blockSignals(True)
        self.node_box.clear()
        for n in self.nodes:
            self.node_box.addItem(n.name)
        for k, n in enumerate(self.nodes):
            if n.remote and n.name == keep:
                self.node_box.setCurrentIndex(k)
        self.node_box.blockSignals(False)

    def _body(self):
        import pyqtgraph as pg
        pg.setConfigOptions(background="w", foreground="k", antialias=False)
        tabs = QTabWidget()
        self.setCentralWidget(tabs)

        # Survey
        outer = QSplitter(Qt.Vertical)
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        self.sv_banner, self.sv_live, row = self._banner(lambda: self.view_block(None))
        left.addLayout(row)
        self.sv_stack = QStackedWidget()
        split = QSplitter(Qt.Vertical)
        self.wf_plot = pg.PlotWidget(labels={"left": "time (s)", "bottom": "MHz"})
        self.wf_img = pg.ImageItem()
        self.wf_img.setColorMap(pg.colormap.get("inferno"))
        self.wf_plot.addItem(self.wf_img)
        self.sp_plot = pg.PlotWidget(labels={"left": "dB", "bottom": "MHz"})
        self.sp_plot.setXLink(self.wf_plot)
        self.sp_curve = self.sp_plot.plot(pen=pg.mkPen("#b06000", width=1))
        split.addWidget(self.wf_plot)
        split.addWidget(self.sp_plot)
        split.setSizes([450, 220])
        self.sv_stack.addWidget(split)
        self.sv_block_pane = ImagePane("Loading block...")
        self.sv_stack.addWidget(self.sv_block_pane)
        left.addWidget(self.sv_stack, 1)
        lay.addLayout(left, 1)
        box = QGroupBox("Status")
        form = QFormLayout(box)
        self.st = {}
        for key, label in (("state", "State"), ("sdr", "Receiver"), ("center", "Centre"),
                           ("chan", "Channel width"), ("blocks", "Blocks done"),
                           ("hits", "Hits logged"), ("cands", "Candidates A / B / C"),
                           ("disk", "Disk used"), ("up", "Running for")):
            self.st[key] = QLabel("-")
            form.addRow(label + ":", self.st[key])
        box.setFixedWidth(270)
        self.st["state"].setWordWrap(True)
        lay.addWidget(box)
        outer.addWidget(w)
        self.sv_table, self.sv_model = self._scan_table(self.view_block, self.download_block)
        gb = QGroupBox("Blocks (one per dwell)")
        QVBoxLayout(gb).addWidget(self.sv_table)
        outer.addWidget(gb)
        outer.setSizes([600, 220])
        outer.setStretchFactor(0, 3)
        outer.setStretchFactor(1, 1)
        self.sv_note = QLabel(self.LINE_ONLY)
        self.sv_note.setVisible(False)
        svw = QWidget()
        svl = QVBoxLayout(svw)
        svl.setContentsMargins(0, 0, 0, 0)
        svl.addWidget(self.sv_note)
        svl.addWidget(outer, 1)
        self.sv_tab = tabs.addTab(svw, "Narrowband search")

        # Hydrogen line
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(LineBoard.GAP)
        self.hl_banner, self.hl_live, row = self._banner(lambda: self.view_scan(None))
        col.addLayout(row)

        def box(title, inner):
            gb = QGroupBox(title)
            lay = QVBoxLayout(gb)
            lay.setContentsMargins(2, 2, 2, 2)
            lay.addWidget(inner)
            return gb
        self.hl_cal = LinePane("No plot yet. A scan takes about 5 minutes.")
        self.hl_raw = ImagePane("No scan yet.")
        self.hl_day = DayPane()
        self.sky = SkyMap()
        self.gb_cal = box("Frequency switched, power above baseline (dB)", self.hl_cal)
        self.gb_raw = box("Uncalibrated (virgo, raw)", self.hl_raw)
        self.gb_sky = box("Sky", self.sky)
        self.hl_table, self.hl_model = self._scan_table(self.view_scan, self.download_scan)
        gb = QGroupBox("Scans")
        QVBoxLayout(gb).addWidget(self.hl_table)
        self.hl_board = LineBoard(self.gb_cal, self.gb_sky, box("Last 24 h", self.hl_day),
                                  self.gb_raw, gb, self.sky, self.hl_raw, self._scans_width)
        col.addWidget(self.hl_board, 1)
        self.hl_tab = tabs.addTab(w, "Hydrogen line")
        self.map_pane = Map3DPane(self.MAP_EMPTY)
        self.map_pane.log = lambda m: self.log.appendPlainText(
            time.strftime('%H:%M:%S  ') + m)
        self.map_tab = tabs.addTab(self.map_pane, "3D")
        self.lsr_pane = Map3DPane(self.MAP_EMPTY, lsr=True)
        self.lsr_pane.log = self.map_pane.log
        self.lsr_tab = tabs.addTab(self.lsr_pane, "VLSR 3D")
        self.stack_pane = StackPane(self.MAP_EMPTY)
        self.stack_pane.raw.log = self.stack_pane.lsr.log = self.map_pane.log
        self.stack_tab = tabs.addTab(self.stack_pane, "Stacked")
        from .binocular import BinocularPane
        self.bino = BinocularPane()
        self.bino_tab = tabs.addTab(self.bino, "Binocular")

        # Candidates
        w = QWidget()
        cv = QVBoxLayout(w)
        self.c_note = QLabel(self.LINE_ONLY)
        self.c_note.setVisible(False)
        cv.addWidget(self.c_note)
        lay = QHBoxLayout()
        cv.addLayout(lay, 1)
        self.c_table = QTableView()
        self.c_model = QStandardItemModel()
        self.c_table.setModel(self.c_model)
        self.c_table.setEditTriggers(QTableView.NoEditTriggers)
        self.c_table.setSelectionBehavior(QTableView.SelectRows)
        self.c_table.setSortingEnabled(True)
        self.c_table.selectionModel().selectionChanged.connect(self.show_cand)
        lay.addWidget(self.c_table, 3)
        right = QVBoxLayout()
        self.c_when = QLabel("")
        right.addWidget(self.c_when)
        self.c_thumb = ImagePane("Select a candidate to see its block.")
        right.addWidget(self.c_thumb, 1)
        lay.addLayout(right, 2)
        self.c_tab = tabs.addTab(w, "Candidates")

        # Log
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setPlaceholderText("Nothing logged yet. A node writes here as it observes; "
                                    "remote nodes are read while this tab is open.")
        self.log_tab = tabs.addTab(self.log, "Log")
        self.tabs = tabs
        tabs.currentChanged.connect(lambda i: i == self.log_tab and self.refresh(force=True))
        tabs.currentChanged.connect(lambda i: self._live_sync())
        self._apply_mode()

    def _live_sync(self):
        """The Binocular tab follows the node shown, and asks it for rows only while
        it is the tab in front."""
        if not hasattr(self, "bino"):
            return
        if self.tabs.currentIndex() != self.bino_tab or getattr(self, "_closing", False):
            self.bino.pause()
            return
        n = self.node()
        if n.remote:
            self.bino.watch(n.base, True)
            return
        adv = self.cfg["advanced"]
        host = str(adv.get("api_bind") or "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        self.bino.watch(f"http://{host}:{int(adv['api_port'])}")

    def narrowband(self):
        return bool((self.cfg.get("app") or {}).get("narrowband", True))

    def _apply_mode(self):
        """Hydrogen line only: the search tabs go away and Start runs the line alone."""
        nb = self.narrowband()
        self.tabs.setTabVisible(self.sv_tab, nb)
        self.tabs.setTabVisible(self.c_tab, nb)
        self.a_seti.setVisible(nb)
        self.a_hline.setText("Start hydrogen line only" if nb else "Start observing")
        if not nb and self.tabs.currentIndex() in (self.sv_tab, self.c_tab):
            self.tabs.setCurrentIndex(self.hl_tab)

        if getattr(self, "sb", None) is not None:
            return                    # called again after Settings: the bar is built once
        self.sb = self.statusBar()
        self.sb_label = ElideLabel()
        self.sb.addPermanentWidget(self.sb_label)
        self.sb.addPermanentWidget(QLabel("   Ayushman Tripathi, www.radioastronomy.in   "))

    def _banner(self, go_live):
        """LIVE / NOT LIVE strip above a plot, with the button that returns to live.
        Returns (label, button, row layout)."""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        lb = QLabel("LIVE")
        lb.setStyleSheet(self.LIVE_CSS)
        btn = QPushButton("SEE LIVE")
        btn.setToolTip("Back to the live plot")
        btn.setStyleSheet("QPushButton { background: #2e9e4f; color: white; font-weight: bold; "
                          "padding: 3px 14px; border-radius: 4px; }"
                          "QPushButton:disabled { background: #bbb; }")
        btn.setEnabled(False)
        btn.clicked.connect(go_live)
        row.addWidget(lb, 1)
        row.addWidget(btn)
        return lb, btn, row

    MAP_EMPTY = "The plot builds up as scans come in."
    LSR_NO_SITE = "Set the site location in Settings to see this plot."
    LINE_ONLY = "This node is observing the hydrogen line only."
    LIVE_CSS = ("QLabel { background: #2e9e4f; color: white; font-weight: bold; "
                "padding: 3px 8px; border-radius: 4px; }")
    NOTLIVE_CSS = ("QLabel { background: #d9822b; color: white; font-weight: bold; "
                   "padding: 3px 8px; border-radius: 4px; }")

    def _set_live(self, label, btn, live, what=""):
        label.setProperty("what", what if live else None)
        if live and getattr(self, "_off", False):
            # the newest data of a node that is not observing now
            label.setText("NOT LIVE" + (f"    {what}" if what else ""))
            label.setStyleSheet(self.NOTLIVE_CSS)
        elif live:
            label.setText("LIVE" + (f"    {what}" if what else ""))
            label.setStyleSheet(self.LIVE_CSS)
        else:
            label.setText(f"NOT LIVE    {what}    Press SEE LIVE to go back to live")
            label.setStyleSheet(self.NOTLIVE_CSS)
        btn.setEnabled(not live)

    def _set_off(self, off):
        """The node stopped or came back: the strips that show its newest data follow."""
        if off == getattr(self, "_off", False):
            return
        self._off = off
        for label, btn in ((self.sv_banner, self.sv_live), (self.hl_banner, self.hl_live)):
            what = label.property("what")
            if not btn.isEnabled():
                self._set_live(label, btn, True, what or "")

    def _scan_table(self, on_view, on_download):
        """A read-only table whose last two columns are View (blue) and Download buttons."""
        view = QTableView()
        model = QStandardItemModel()
        view.setModel(model)
        view.setEditTriggers(QTableView.NoEditTriggers)
        view.setSelectionBehavior(QTableView.SelectRows)
        view.setSelectionMode(QTableView.SingleSelection)
        view.verticalHeader().setVisible(False)
        d_view = ButtonDelegate("#1f6fd0", view)
        d_dl = ButtonDelegate("#5a6b7d", view)
        d_view.clicked.connect(lambda r, c: on_view(model.item(r, 1).text()))
        d_dl.clicked.connect(lambda r, c: on_download(model.item(r, 1).text()))
        view.setProperty("delegates", (d_view, d_dl))      # keep them alive
        return view, model

    def _scans_width(self, board_w):
        """The width the scan list needs to show its columns whole. A narrow window
        drops the noise column, a narrower one the velocity."""
        t = self.hl_table
        if not self.hl_model.columnCount():
            return 0
        t.setColumnHidden(5, board_w < 1500)
        t.setColumnHidden(4, board_w < 1300)
        gb = t.parentWidget()
        return (t.horizontalHeader().length() + t.verticalScrollBar().sizeHint().width()
                + 2 * t.frameWidth() + LineBoard._chrome(gb)[0] + 2)

    def _fill_scan_table(self, view, model, headers, rows):
        """Rows get View and Download cells appended; the key is always column 1."""
        self._fill(model, view, headers + ["", ""], [r + ["View", "Download"] for r in rows])
        d_view, d_dl = view.property("delegates")
        nv, nd = len(headers), len(headers) + 1
        view.setItemDelegateForColumn(nv, d_view)
        view.setItemDelegateForColumn(nd, d_dl)
        hh = view.horizontalHeader()
        hh.setStretchLastSection(False)
        hh.setSectionResizeMode(nv, QHeaderView.Fixed)
        hh.setSectionResizeMode(nd, QHeaderView.Fixed)
        view.setColumnWidth(nv, 72)
        view.setColumnWidth(nd, 96)
        hh.setSectionResizeMode(0, QHeaderView.Stretch)

    # ---- data
    def node(self):
        i = max(0, self.node_box.currentIndex())
        return self.nodes[i] if i < len(self.nodes) else self.nodes[0]

    REMOTE_EVERY_S = 30     # a remote node may sit on a metered link: poll it gently

    def refresh(self, force=False):
        n = self.node()
        if force:
            self._force = True
        cur = getattr(self, "_poll", None)
        if cur is not None and cur.isRunning():
            if cur.node is n:
                # a click must not be dropped: rerun as soon as this poll ends
                if force or getattr(self, "_force", False):
                    self._pending = True
                return
            # the user moved to another node: let go of this one's files mid-transfer
            cur.cancel = True
            self._pending = False           # the node change forces a fresh poll anyway
            self.__dict__.setdefault("_old_polls", []).append(cur)
            cur.finished.connect(self._old_poll_done)
        if n.remote:
            last = getattr(self, "_last_remote", {}).get(n.base, 0)
            if time.time() - last < self.REMOTE_EVERY_S and not getattr(self, "_force", False):
                return
            self.__dict__.setdefault("_last_remote", {})[n.base] = time.time()
        self._force = False
        running = self.proc is not None and self.proc.state() != QProcess.NotRunning
        self._poll = Poller(n, getattr(self, "_hl_selected", None), running, self.cfg,
                            want_block=getattr(self, "_sv_selected", None),
                            want_log=self.tabs.currentIndex() == self.log_tab)
        self._poll.done.connect(lambda d, n=n: self.apply(n, d))
        self._poll.part.connect(lambda d, n=n: self.apply(n, d))
        # bound methods: a lambda capturing the thread would keep it alive forever
        self._poll.finished.connect(self._poll_finished)
        self._poll.start()

    def _poll_finished(self):
        p = self.sender()
        if p is getattr(self, "_poll", None) and getattr(self, "_pending", False):
            self._pending = False
            p.wait(200)
            self.refresh(force=True)

    def _old_poll_done(self):
        old = getattr(self, "_old_polls", [])
        p = self.sender()
        if p in old:
            old.remove(p)

    def apply(self, n, d):
        if n is not self.node():
            return
        idx = d["index"]
        if idx is None:
            why = "daily data budget spent" if getattr(n, "over_budget", False) else "unreachable"
            if d.get("error"):
                why = f"could not read the node's files: {d['error']}"
            self._set_off(True)
            self.st["state"].setText(why)
            self.sb_label.setText(f"{n.name}    {why} at {n.base}")
            if self.wf_plot.plotItem.titleLabel.text == "Waterfall (loading)":
                self.wf_plot.setTitle(f"Waterfall ({why})")
                self.sp_plot.setTitle(f"Spectrum ({why})")
                for pane in (self.hl_cal, self.hl_raw, self.map_pane, self.lsr_pane,
                             self.stack_pane, self.sv_block_pane, self.c_thumb):
                    if pane.text() == "Loading...":
                        pane.setText(f"Node {why}.")
            ours = self.proc is not None and self.proc.state() != QProcess.NotRunning
            self.a_stop.setEnabled(ours and not n.remote)
            self.a_seti.setEnabled(not ours and not n.remote)
            self.a_hline.setEnabled(not ours and not n.remote)
            return
        self._last_idx = idx
        s = idx.get("status", {})
        cu = idx.get("curate", {})
        raw_state = state = str(s.get("state", "not running"))
        # our own child observes the local node only; a remote node is judged by its status
        running = (not n.remote and self.proc is not None
                   and self.proc.state() != QProcess.NotRunning)
        self.sv_note.setVisible(s.get("mode") == "hline")
        self.c_note.setVisible(s.get("mode") == "hline")
        if s.get("mode") == "hline":
            # a node with the line alone has nothing on the search tabs: open on its data,
            # once per node, so the tabs can still be clicked
            if (getattr(self, "_hl_opened", None) != n.base
                    and self.tabs.currentIndex() in (self.sv_tab, self.c_tab)):
                self.tabs.setCurrentIndex(self.hl_tab)
            self._hl_opened = n.base
        try:
            age = time.time() - float(s.get("ts") or 0)
        except (TypeError, ValueError):
            age = float("inf")
        # a calibration writes no status while it records (one hydrogen-line scan long)
        allow = max(3 * float(s.get("dwell_s") or 150) + 60,
                    1.5 * float(s.get("cal_s") or 0) + 60 if raw_state == "calibrating" else 0)
        dead = (s and not n.remote and not running and raw_state != "stopped"
                and not lock.holder(self.cfg["state_dir"]))
        if dead:
            # nothing holds the folder: the observer was killed or the power went
            state = f"not running (last status: {raw_state})"
        elif s and age > allow and not running:
            state = f"stale, last seen {_ago(age)} ago"
        elif s.get("mode") == "hline":
            state = f"hydrogen line: {state}"
        elif s.get("seti") is False:
            state = f"{state} (hydrogen line only, FFT too small for the narrowband search)"
        self._set_off(not running and (
            not s or bool(dead) or raw_state in ("stopped", "not running") or age > allow))
        if getattr(n, "over_budget", False):
            state += "  (daily data budget spent, panels frozen)"
        self.st["state"].setText(state)
        self.st["sdr"].setText(str(s.get("sdr", "-")))
        # every field is set each time: a node without a key must not show the last node's
        self.st["center"].setText(f"{s['center_hz'] / 1e6:.4f} MHz" if s.get("center_hz") else "-")
        self.st["chan"].setText(f"{s['chan_bw_hz']:.2f} Hz" if s.get("chan_bw_hz") else "-")
        self.st["blocks"].setText(str(s.get("blocks", "-")))
        self.st["hits"].setText(str(s.get("hits_total", "-")))
        if cu:
            a, b, c = cu.get("tierA", 0), cu.get("tierB", 0), cu.get("tierC", 0)
            oc = cu.get("oncomb_review", 0)
            self.st["cands"].setText(f"{a} / {b} / {c}" + (f"   ({oc} on comb)" if oc else ""))
        else:
            self.st["cands"].setText("-")
        self.st["disk"].setText(f"{s['footprint_mb'] / 1000:.2f} GB"
                                if s.get("footprint_mb") is not None else "-")
        up = s.get("uptime_s")
        self.st["up"].setText(f"{up // 3600} h {(up % 3600) // 60} min"
                              if isinstance(up, int) else "-")
        held = (not running) and not n.remote and bool(lock.holder(self.cfg["state_dir"]))
        self.a_stop.setEnabled(running)
        if held:
            state = f"in use by another process (pid {lock.holder(self.cfg['state_dir'])})"
            self.st["state"].setText(state)
        self.a_seti.setEnabled(not running and not n.remote and not held)
        self.a_hline.setEnabled(not running and not n.remote and not held)
        api_s = f"    api {s['api']}" if s.get("api") else ""
        self.sb_label.setText(f"{n.name}    {state}    {'remote' if n.remote else n.base}{api_s}")
        if "npz" not in d:
            return                          # status only: the files are still on their way
        self._refresh_waterfall(d["npz"], s.get("ts"))
        if n.remote:
            view = {"dish": s.get("dish") or {"az": 0, "el": 90},
                    "site": s.get("site") or {}, "center_mhz": (s.get("center_hz") or 1420e6) / 1e6}
        else:
            view = dict(self.cfg)
            if d.get("dish"):
                view["dish"] = d["dish"]
        if "hl_raw" in d:
            self._refresh_hline(d)
            try:
                self._refresh_lsr(d.get("hist"), view)
            except Exception:               # this plot must never hold up the other tabs
                self._lsr_key = None
                self.lsr_pane.set_data(None)
                self.stack_pane.set_data(None)
        if d.get("partial"):
            return                          # the tables and the log come with the full result
        self._refresh_blocks(d)
        self._refresh_cands(d["cands"])
        self.sky.load_background()
        # a selected H-line scan shows the sky as it was then, from the scan's own header
        t_scan, dish_scan = self._scan_pointing(d)
        if dish_scan:
            view["dish"] = dict(view["dish"], **dish_scan)
        self.sky.update_pointing(view, n.name if n.remote else self.cfg["name"], t_scan)
        self.hl_board.place()                # the text under the map may take another line
        # 7: the log tab mirrors survey.log (local file, or the node's tail endpoint while
        # the tab is open); a child started from here appends its own output live instead
        if not running and d["log"]:
            txt = d["log"].decode(errors="replace")[-20000:]
            if n.remote:
                txt = txt.split("\n", 1)[-1] if "\n" in txt else txt   # drop the cut first line
            # compared with what was set last: the box holds the text its own way (line
            # ends on Windows), and anything appended since is replaced as before
            if (txt != getattr(self, "_log_src", None)
                    or self.log.toPlainText() != getattr(self, "_log_set", None)):
                self.log.setPlainText(txt)
                self._log_src, self._log_set = txt, self.log.toPlainText()
                self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def _refresh_waterfall(self, b, ts):
        if getattr(self, "_wf_ts", None) == ts and ts is not None:
            return
        if not b:
            self._wf_ts = None
            self.wf_img.clear()
            self.sp_curve.setData([], [])
            self.wf_plot.setTitle("Waterfall (no block recorded yet)")
            self.sp_plot.setTitle("Spectrum")
            return
        try:
            z = np.load(io.BytesIO(b))
            wf = z["waterfall"].astype(np.float32)
            sp = z["spectrum"].astype(np.float32)
            cb, c0 = float(z["chan_bw"]), float(z["center_hz"])
            nch, rs = int(z["n_chan"]), float(z["row_s"])
            when = stamp(str(z["utc"]) if "utc" in z.files else "",
                         str(z["local"]) if "local" in z.files else "")
        except Exception:
            return
        self.wf_plot.setTitle(f"Waterfall, block recorded {when}" if when else "Waterfall")
        self.sp_plot.setTitle(f"Spectrum, block recorded {when}" if when else "Spectrum")
        self._wf_ts = ts
        f_lo = (c0 - nch * cb / 2) / 1e6
        f_hi = (c0 + nch * cb / 2) / 1e6
        lg = 10 * wf   # stored as log10
        self.wf_img.setImage(lg.T, autoLevels=False,
                             levels=(np.percentile(lg, 5), np.percentile(lg, 99.5)))
        self.wf_img.setRect(f_lo, 0, f_hi - f_lo, wf.shape[0] * rs)
        xs = f_lo + (np.arange(sp.size) + 0.5) * (f_hi - f_lo) / sp.size
        self.sp_curve.setData(xs, 10 * np.log10(sp + 1e-6))
        if getattr(self, "_wf_span", None) != (f_lo, f_hi):
            self._wf_span = (f_lo, f_hi)      # only a new tuning resets a zoom
            self.wf_plot.setXRange(f_lo, f_hi, padding=0)

    def _refresh_lsr(self, hist, view):
        """The 3D plot again, with each scan moved onto the LSR velocity axis for where
        the dish points, and the same days stacked along right ascension."""
        from . import lsr
        panes = (self.lsr_pane, self.stack_pane)
        if hist is None or not hist.size:
            self._lsr_key = None
            for p in panes:
                p.set_data(None)
            return
        radec = lsr.radec_of_dish(view, hist["t"])
        if radec is None:
            self._lsr_key = None
            for p in panes:
                p.set_data(None)
                p.setText(self.LSR_NO_SITE)
            return
        at = (view["dish"].get("az"), view["dish"].get("el"),
              view["site"].get("lat"), view["site"].get("lon"))
        key = (int(hist.size), float(hist["t"].max()), self.node().name, at)
        if key == getattr(self, "_lsr_key", None):
            return
        self._lsr_key = key
        moved = lsr.shifted(hist, lsr.of_dish(view, hist["t"], radec))
        self.lsr_pane.image.set_data(None)
        self.lsr_pane.set_rows(moved, self.node().name, tag=at)
        self.stack_pane.set_rows(hist, moved, radec[:, 0] / 15.0, self.node().name, tag=at)

    def _refresh_hline(self, d):
        head, rows = d["scans"]
        rows = [r for r in rows if len(r) > 1]       # a torn last line must not stop the GUI
        sel = getattr(self, "_hl_selected", None)
        by_file = {r[1].replace(".dat", ""): r for r in rows if len(r) > 1}
        if sel and "sel_raw" in d:
            cal, raw, row = d["sel_cal"], d["sel_raw"], by_file.get(sel)
        else:
            cal, raw = d["hl_cal"], d["hl_raw"]
            row = rows[-1] if rows else None
        when = ""
        if row:
            when = stamp(row[5] if len(row) > 5 else "", scan_when(row))
        elif sel:
            when = scan_time(sel)
        hist = d.get("hist")
        self.hl_cal.set_data(cal)
        drawn = self._draw_scan(hist, row)
        self.hl_raw.set_data(raw)
        # a scan picked from the list is pointed out in the 24 h
        self.hl_day.set_rows(hist, node_tz(rows), scan_unix(row) if sel and row else None)
        self.map_pane.set_data(d.get("map3d"))
        self.map_pane.set_rows(hist, self.node().name)
        if sel and "sel_raw" in d:
            self._set_live(self.hl_banner, self.hl_live, False,
                           f"scan {when}{self._hdr_summary(d.get('sel_hdr'))}")
        else:
            self._set_live(self.hl_banner, self.hl_live, True,
                           f"latest scan {when}" if when else "")
        self.gb_cal.setVisible(bool(cal) or drawn or not raw)
        self.gb_raw.setVisible(bool(raw) or not (cal or drawn))
        if head and rows != getattr(self, "_hl_rows", None):
            self._hl_rows = rows
            self._fill_scan_table(
                self.hl_table, self.hl_model,
                ["Time", "Scan", "Line peak (dB)", "Line peak (%)", "Velocity (km/s)",
                 "Noise (dB rms)", "Calibrated"],
                [[q[0], q[1], q[6], q[2], q[3], q[7], "yes" if q[4] == "1" else "no"]
                 for q in ((r + [""] * 9)[:9] for r in rows[::-1] if len(r) > 1)])
            # the board gives the list the width of its columns, so none of them stretches;
            # the file name stays in the model (it is the key) but is not shown
            self.hl_table.horizontalHeader().setSectionResizeMode(
                0, QHeaderView.ResizeToContents)
            for c in (1, 3, 6):
                self.hl_table.setColumnHidden(c, True)
        self.hl_board.place()

    def _draw_scan(self, hist, row):
        """Draw the scan of this scans.csv row from its history row. False when the row
        or its numbers are not there: the node's own picture is shown then."""
        r = lineview.row_at(hist, scan_unix(row)) if row else None
        try:
            db, kms, rms = float(row[6]), float(row[3]), float(row[7])
        except (IndexError, TypeError, ValueError):
            r = None
        if r is None:
            return self.hl_cal.set_row(None)
        n = self.node()
        return self.hl_cal.set_row(
            r, rms, kms, db,
            (n.name if n.remote else self.cfg["name"], f"scan {scan_when(row)}",
             f"noise {rms:.4f} dB rms per channel"))

    @staticmethod
    def _hdr_dict(b):
        """key=value lines of a scan's .header as a dict."""
        h = {}
        for line in (b or b"").decode(errors="replace").splitlines():
            k, _, v = line.partition("=")
            h[k.strip()] = v.strip()
        return h

    def _scan_pointing(self, d):
        """(t_unix, {'az','el'}) of the selected H-line scan, each None when unknown or live."""
        sel = getattr(self, "_hl_selected", None)
        if not sel or "sel_raw" not in d:
            return None, None
        t = None
        for r in d["scans"][1]:
            if len(r) > 5 and r[1].replace(".dat", "") == sel:
                t = scan_unix(r)
                break
        h = self._hdr_dict(d.get("sel_hdr"))
        if t is None and h.get("mjd"):                      # scans from before the utc column
            with contextlib.suppress(ValueError):
                t = (float(h["mjd"]) - 40587.0) * 86400.0
        dish = None
        aa = (h.get("az_alt") or "").split()
        if len(aa) == 2:
            with contextlib.suppress(ValueError):
                dish = {"az": float(aa[0]), "el": float(aa[1])}
        return t, dish

    @staticmethod
    def _hdr_summary(b):
        """'  az 28.4 el 55.1, gains 14/15/15, 144 s' from a scan's .header, or ''."""
        if not b:
            return ""
        h = Main._hdr_dict(b)
        parts = []
        if h.get("az_alt"):
            aa = h["az_alt"].split()
            if len(aa) == 2:
                parts.append(f"az {aa[0]} el {aa[1]}")
        g = [h.get(k) for k in ("rf_gain", "if_gain", "bb_gain")]
        if all(g):
            parts.append("gains " + "/".join(g))
        if h.get("duration"):
            parts.append(f"{h['duration']} s")
        return ("   " + ", ".join(parts)) if parts else ""

    def _refresh_blocks(self, d):
        head, rows = d.get("blocks") or ([], [])
        sel = getattr(self, "_sv_selected", None)
        if sel:
            self.sv_stack.setCurrentIndex(1)
            png = d.get("sel_block")
            if png:
                self.sv_block_pane.set_data(png)
            by_utc = {r[0]: r for r in rows if r}
            r = by_utc.get(sel)
            if not png and "sel_block" in d:
                self.sv_block_pane.set_data(None)
                if r and len(r) > 2 and r[2] == "":
                    self.sv_block_pane.setText("Plots are switched off on this node, so this "
                                               "block has no picture. Its hits can still be "
                                               "downloaded.")
                else:
                    self.sv_block_pane.setText("That block's picture is no longer on the node "
                                               "(old thumbnails are rotated out).")
            when = stamp(sel, r[1] if r and len(r) > 1 else "")
            extra = ""
            if r and len(r) > 5 and r[3] != "":
                extra = f"   {r[3]} hit(s), {r[4]} carrier(s), top SNR {r[5]}"
            self._set_live(self.sv_banner, self.sv_live, False, f"block {when}{extra}")
        else:
            self.sv_stack.setCurrentIndex(0)
            self._set_live(self.sv_banner, self.sv_live, True)
        if head and rows != getattr(self, "_sv_rows", None):
            self._sv_rows = rows
            out = []
            for r in rows[::-1]:
                if not r:
                    continue
                r = r + [""] * (7 - len(r))
                out.append([r[1] or stamp(r[0]), r[0], r[3], r[4], r[5]])
            self._fill_scan_table(self.sv_table, self.sv_model,
                                  ["Time", "Block (UTC)", "Hits", "Carriers", "Top SNR"], out)

    def _refresh_cands(self, cands):
        head, rows = cands
        rows = [r for r in rows if len(r) >= 9]         # a row cut short has no image name
        if head and self.c_thumb.text() == "Loading...":
            # the table has arrived; the pane only changes again when a row is clicked
            self.c_thumb.setText("No candidates yet." if not rows
                                 else "Select a candidate to see its block.")
        if head and rows != getattr(self, "_c_rows", None):
            self._c_rows = rows
            self._fill(self.c_model, self.c_table,
                       ["Tier", "UTC", "Local time", "Frequency (Hz)", "Drift (Hz/s)", "SNR",
                        "Width (Hz)", "Rows lit", "Image"],
                       rows)

    def _fill(self, model, view, headers, rows):
        model.clear()
        model.setHorizontalHeaderLabels(headers)
        model.setSortRole(Qt.UserRole)
        for r in rows:
            items = []
            for v in r:
                it = QStandardItem(v)
                try:
                    it.setData(float(v), Qt.UserRole)
                except ValueError:
                    it.setData(v, Qt.UserRole)
                items.append(it)
            model.appendRow(items)
        view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        view.horizontalHeader().setStretchLastSection(True)

    def show_cand(self):
        idx = self.c_table.selectionModel().selectedRows()
        if not idx:
            return
        r = idx[0].row()
        thumb = self.c_model.item(r, 8).text()
        when = stamp(self.c_model.item(r, 1).text(), self.c_model.item(r, 2).text())
        self.c_when.setText(f"Block recorded {when}" if when else "")
        self._c_sel = thumb
        if thumb:
            n = self.node()
            self.c_thumb.set_data(None)
            self.c_thumb.setText("Loading...")
            self._c_load = self._call(lambda: n.get(f"waterfalls/{thumb}"),
                                      lambda b, t=thumb, n=n: self._c_sel == t and n is self.node()
                                      and self.c_thumb.set_data(
                                          None if isinstance(b, Exception) else b))

    def view_scan(self, key):
        """View one hydrogen-line scan (key = 'obs_..._...' or None for live)."""
        self._hl_selected = key.replace(".dat", "") if key else None
        self.refresh(force=True)

    def view_block(self, key):
        """View one SETI block by its UTC stamp, or None for live."""
        self._sv_selected = key or None
        if key:
            self.sv_block_pane.set_data(None)
            self.sv_block_pane.setText("Loading block...")
        self.refresh(force=True)

    def download_scan(self, key):
        row = next((r for r in self._hl_rows or [] if r[1] == key), None)
        self._download("hline", key.replace(".dat", ""), f"scan {scan_when(row) or scan_time(key)}")

    def download_block(self, key):
        self._download("block", key, f"block {stamp(key)}")

    def _download(self, kind, key, what):
        if getattr(self, "_dl", None) is not None and self._dl.isRunning():
            QMessageBox.information(self, "Download", "A download is still running.")
            return
        dest = QFileDialog.getExistingDirectory(
            self, f"Save {what} to folder",
            self.cfg.get("last_download_dir") or os.path.expanduser("~"))
        if not dest:
            return
        self.cfg["last_download_dir"] = dest
        with contextlib.suppress(Exception):
            cfg = config.load(self.cfg_path)     # the file as it is now, not as the window read it
            cfg["last_download_dir"] = dest
            config.save(cfg, self.cfg_path)
        self._dl = Downloader(self.node(), kind, key, dest,
                              filters=bool((getattr(self, "_last_idx", None) or {}).get("tail")))
        self._dl.done.connect(lambda msg: QMessageBox.information(self, "Download", msg))
        self._dl.start()
        self.sb.showMessage(f"Downloading {what}...", 5000)

    # ---- actions
    def start(self, verb):
        if self.proc is not None and self.proc.state() != QProcess.NotRunning:
            return
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._proc_out)
        self.proc.finished.connect(self._proc_finished)
        self.proc.errorOccurred.connect(self._proc_error)
        self._child_out = []
        self._proc_dir = self.cfg["state_dir"]     # a later Settings change must not lose it
        self._verb = verb
        # a frozen app (PyInstaller) is its own interpreter: the executable takes the verb
        args = [] if getattr(sys, "frozen", False) else ["-m", "aquila.cli"]
        if self.cfg_path:
            args += ["-c", self.cfg_path]
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.cfg["state_dir"], "stop"))
        env = QProcessEnvironment.systemEnvironment()
        env.insert(lock.APP_PID_ENV, str(os.getpid()))     # the observer ends if this app dies
        self.proc.setProcessEnvironment(env)
        self.proc.start(sys.executable, args + [verb])
        self.refresh()

    def _proc_out(self):
        txt = bytes(self.proc.readAllStandardOutput()).decode(errors="replace").rstrip()
        if txt:
            self.log.appendPlainText(txt)
            self._child_out = (getattr(self, "_child_out", []) + txt.splitlines())[-40:]

    def _proc_finished(self, code, status):
        self._clear_stop()
        if code != 0 and status == QProcess.NormalExit and not getattr(self, "_closing", False):
            # startup errors go to the child's output, which the log tab replaces with
            # survey.log on the next poll: show them where they stay
            tail = "\n".join(getattr(self, "_child_out", [])[-12:]) or f"exit code {code}"
            self.sb.showMessage(f"Observer stopped with an error (exit {code})", 15000)
            QMessageBox.warning(self, "Aquila Radio Astronomy", f"The observer stopped:\n\n{tail}")
        self.refresh()

    def _proc_error(self, err):
        if err == QProcess.FailedToStart:
            QMessageBox.warning(self, "Aquila Radio Astronomy",
                                f"Could not start the observer: {self.proc.errorString()}")

    def _stop_file(self):
        return os.path.join(getattr(self, "_proc_dir", None) or self.cfg["state_dir"], "stop")

    def _write_stop(self):
        with contextlib.suppress(OSError):
            open(self._stop_file(), "w").close()

    def _clear_stop(self):
        with contextlib.suppress(OSError):
            os.remove(self._stop_file())

    def _ask_stop(self):
        """The observer acts on the stop file within a second, on every OS; SIGTERM too."""
        self._write_stop()
        if sys.platform != "win32":
            self.proc.terminate()

    def stop(self, refresh=True):
        p = self.proc
        if p is not None and p.state() != QProcess.NotRunning:
            self._ask_stop()
            self.sb.showMessage("Stopping...", 5000)
            left = [STOP_WAIT_S]

            def again():
                # an observer still starting up clears the stop file it finds: ask each
                # second until it is gone, and end it if it is not gone in time
                if p.state() == QProcess.NotRunning:
                    return
                left[0] -= 1
                if left[0] <= 0:
                    p.kill()
                    return
                self._write_stop()
                QTimer.singleShot(1000, again)
            QTimer.singleShot(1000, again)
        if refresh:
            self.refresh()

    def closeEvent(self, e):
        p = self.proc
        running = p is not None and p.state() != QProcess.NotRunning
        if running and e.spontaneous() and not getattr(self, "_closing", False):
            # a node is often left running for weeks: one stray click must not end it
            r = QMessageBox.question(self, "Aquila Radio Astronomy",
                                     "Closing the app stops observing. Close anyway?")
            if r != QMessageBox.Yes:
                e.ignore()
                return
        self._closing = True
        self.timer.stop()
        self.bino.close_down()
        if running:
            self._ask_stop()
            for _ in range(STOP_WAIT_S):
                if p.waitForFinished(1000) or p.state() == QProcess.NotRunning:
                    break
                self._write_stop()               # one written during its start-up is cleared
            else:
                p.kill()
                p.waitForFinished(5000)
            self._clear_stop()
        for t in getattr(self, "_old_polls", []):
            t.cancel = True
        if getattr(self, "_poll", None) is not None:
            self._poll.cancel = True
        for t in ([getattr(self, "_poll", None), getattr(self, "_dl", None)]
                  + list(getattr(self, "_old_polls", [])) + list(getattr(self, "_calls", []))):
            if t is not None and t.isRunning():
                t.wait(15000)
        e.accept()

    def _call(self, fn, on_done):
        """Run fn off the GUI thread, then on_done(result or exception) on it."""
        t = Call(fn)
        t.done.connect(on_done)
        self.__dict__.setdefault("_calls", []).append(t)
        t.finished.connect(self._call_done)
        t.start()
        return t

    def _call_done(self):
        calls = getattr(self, "_calls", [])
        t = self.sender()
        if t in calls:
            calls.remove(t)

    def _fill_recent(self):
        self.recent_menu.clear()
        remote = [n for n in self.nodes if n.remote]
        if not remote:
            a = self.recent_menu.addAction("(none yet)")
            a.setEnabled(False)
            return
        for n in remote:
            a = self.recent_menu.addAction(f"{n.name}    {n.base}")
            a.triggered.connect(lambda _=False, n=n: self._select_node(n))

    def _select_node(self, n):
        self.node_box.setCurrentIndex(self.nodes.index(n))

    def connect_node(self):
        remembered = self.cfg.get("remote_nodes") or []
        start = remembered[-1]["url"] if remembered else "http://"
        url, ok = QInputDialog.getText(self, "Connect to node",
                                       "Node address (http://host:8090):", text=start)
        if ok and url.strip():
            base = url.strip().rstrip("/")
            if base[:7].upper() in ("HTTP://", "HTTPS:/"):     # Caps Lock is not a folder
                base = base[:8].lower() + base[8:]
            for k, existing in enumerate(self.nodes):
                if existing.remote and existing.base == base:
                    self.node_box.setCurrentIndex(k)
                    return
            n = Node(base, base)
            self.sb.showMessage(f"Connecting to {base}...")
            self._connect_call = self._call(n.index, lambda idx, n=n, url=url:
                                            self._connect_answer(n, url, idx))

    def _connect_answer(self, n, url, idx):
        self.sb.clearMessage()
        if not idx or isinstance(idx, Exception):
            QMessageBox.warning(self, "Connect to node", "No node answered at that address.")
            return
        n.name = idx.get("status", {}).get("name") or url
        self.nodes.append(n)
        self._fill_nodes()
        self.node_box.setCurrentIndex(len(self.nodes) - 1)
        self._remember(n)

    def _remember(self, n):
        cfg = config.load(self.cfg_path)
        saved = [r for r in cfg.get("remote_nodes") or [] if r.get("url") != n.base]
        cfg["remote_nodes"] = saved + [{"name": n.name, "url": n.base, "token": n.token}]
        config.save(cfg, self.cfg_path)
        self.cfg["remote_nodes"] = cfg["remote_nodes"]

    def forget_node(self):
        n = self.node()
        if not n.remote:
            return
        cfg = config.load(self.cfg_path)
        cfg["remote_nodes"] = [r for r in cfg.get("remote_nodes") or [] if r.get("url") != n.base]
        config.save(cfg, self.cfg_path)
        self.cfg["remote_nodes"] = cfg["remote_nodes"]
        self.nodes.remove(n)
        self._fill_nodes()
        self.node_box.setCurrentIndex(0)

    def settings(self):
        self.cfg = config.load(self.cfg_path)
        dlg = Settings(self.cfg, self, self._local_sdr())
        try:
            self._settings_dialog(dlg)
        finally:
            self._retire_dialog(dlg)

    def _retire_dialog(self, dlg):
        """One dialog per open would pile up otherwise; its SDR checks must end first, and
        the window waits for them on close."""
        busy = [t for t in (getattr(dlg, "_probe", None), getattr(dlg, "_scan", None))
                if t is not None and t.isRunning()]
        if not busy:
            dlg.deleteLater()
            return
        left = [len(busy)]

        def one_done():
            left[0] -= 1
            if not left[0]:
                dlg.deleteLater()
        self._calls = getattr(self, "_calls", []) + busy
        for t in busy:
            t.finished.connect(one_done)

    def _local_sdr(self):
        """Name of the SDR this computer's node is observing with now, or None."""
        try:
            st = (self.nodes[0].index() or {}).get("status") or {}
            running = self.proc is not None and self.proc.state() != QProcess.NotRunning
            allow = 3 * float(st.get("dwell_s") or 150) + 60
            fresh = time.time() - float(st.get("ts") or 0) < allow
            if st.get("sdr") and st.get("state") != "stopped" and (running or
                    (fresh and lock.holder(self.cfg["state_dir"]))):
                return st["sdr"]
        except Exception:
            pass
        return None

    def _settings_dialog(self, dlg):
        if dlg.exec() == QDialog.Accepted:
            self.cfg = dlg.apply()
            want = self.cfg.pop("_autostart", None)
            if want is not None and want != autostart.enabled():
                try:
                    autostart.set_enabled(want, self.cfg.get("_path") or self.cfg_path)
                except OSError as ex:
                    QMessageBox.warning(self, "Settings",
                                        f"Could not change the login setting: {ex}")
            self._save_cfg(self.cfg)

    def open_folder(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.cfg["state_dir"]))

    def about(self):
        box = QMessageBox(self)
        box.setWindowTitle("Aquila Radio Astronomy")
        box.setIconPixmap(QPixmap(ICON).scaled(96, 96, Qt.KeepAspectRatio,
                                               Qt.SmoothTransformation))
        box.setText(
            f"Aquila Radio Astronomy {__version__}\n{EDITION}\n\n"
            "Narrowband search and hydrogen line observing with a dish and an SDR.\n\n"
            "Ayushman Tripathi\n"
            "www.radioastronomy.in\n\n"
            "GPL-3.0-or-later: free to use and modify, derived works must stay open.\n"
            "Source code: github.com/ayushman-t/aquila-radio-astronomy\n\n"
            "Hydrogen line plots by Virgo (astro-virgo, GPL-3), "
            "github.com/0xCoto/Virgo.")
        box.exec()


def snap_usb_blocked():
    """True inside a snap whose raw-usb plug is not connected: no receiver can be
    opened until the user allows it. snapctl answers from inside the sandbox."""
    if not os.environ.get("SNAP_NAME"):
        return False
    try:
        rc = subprocess.run(["snapctl", "is-connected", "raw-usb"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=5).returncode
    except (OSError, subprocess.SubprocessError):
        return False            # cannot tell: do not nag
    return rc != 0


def flush_std():
    """Flush stdout and stderr before a hard exit. A windowed build (PyInstaller
    console=False) has neither, so None is the normal case there."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.flush()


def hard_exit(rc):
    """End the process now, with nothing run on the way out."""
    if sys.platform == "win32":
        # os._exit still lets every DLL run its unload code on Windows, and Qt's
        # crashes there with the application object alive: an error record per close
        import ctypes
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k.TerminateProcess(k.GetCurrentProcess(), rc & 0xFFFFFFFF)
    os._exit(rc)


def main(cfg_path=None):
    # the window must carry the name of its desktop entry or GNOME shows a generic
    # icon: X11 matches StartupWMClass against argv[0] (always "aquila-gui"), Wayland
    # matches the desktop file id, which a snap prefixes with its own name
    sys.argv[0] = "aquila-gui"
    app = QApplication(sys.argv)
    app.setApplicationName("aquila-radio-astronomy")      # becomes the WM_CLASS class
    snap = os.environ.get("SNAP_NAME")
    app.setDesktopFileName(f"{snap}_aquila-radio-astronomy" if snap else "aquila-radio-astronomy")
    from PySide6.QtGui import QIcon
    app.setWindowIcon(QIcon(ICON))
    try:
        w = Main(cfg_path)
    except RuntimeError as e:
        QMessageBox.critical(None, "Aquila Radio Astronomy", str(e))
        sys.exit(1)
    # logging out or shutting down closes the window too: never stop that with a question
    app.commitDataRequest.connect(lambda *_: setattr(w, "_closing", True))
    w.show()
    rc = app.exec()
    # a worker thread still waiting on a dead node must not abort the exit
    flush_std()
    hard_exit(rc)


if __name__ == "__main__":
    main()
