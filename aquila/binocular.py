# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""The Binocular tab: what the dish sees right now, from the capture already running.
Spectrum of the last seconds, a short waterfall, the band power. It only reads."""
import time
import urllib.error
import urllib.request

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QSplitter,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from . import live

H_MHZ = 1420.405751768
SPAN_S = 180
STALE_S = 5.0              # no row for this long: the node is between captures
HITS_EVERY_S = 20.0        # how often the search's finds are asked for
LABELS = 12                # finds that get their drift written beside them


class LiveFeed(QThread):
    """Asks a node once a second for the rows newer than the last one it sent."""
    got = Signal(object)
    note = Signal(str)          # "" rows are coming, else "old", "budget" or "down"
    found = Signal(object)      # the search's finds of the last half hour

    def __init__(self, base, after=0.0):
        super().__init__()
        self.base = base
        self.after = float(after)
        self.halt = False
        self.hits = False       # ask for the finds too
        self._hits_at = 0.0

    def ask_hits(self):
        """The finds, or None when the node has none to give."""
        try:
            url = f"{self.base}/live/hits?after={time.time() - live.MARK_S:.0f}"
            with urllib.request.urlopen(url, timeout=4) as r:
                if r.headers.get("X-Aquila-Live") != "1":
                    return None
                return live.hits_from(r.read())
        except Exception:
            return None

    def ask(self):
        """(rows or None, note)"""
        try:
            url = f"{self.base}/live?after={self.after!r}"      # exact: no row sent twice
            with urllib.request.urlopen(url, timeout=4) as r:
                if r.headers.get("X-Aquila-Live") != "1":
                    return None, "old"
                rows = live.rows_from(r.read())
        except urllib.error.HTTPError as e:
            return None, {404: "old", 429: "budget"}.get(e.code, "down")
        except Exception:
            return None, "down"
        if rows.size:
            self.after = max(self.after, float(rows["t"].max()))
        return rows, ""

    def run(self):
        while not self.halt:
            rows, note = self.ask()
            if self.halt:
                return
            self.note.emit(note)
            if rows is not None and rows.size:
                self.got.emit(rows)
            if self.hits and not note and time.monotonic() - self._hits_at > HITS_EVERY_S:
                self._hits_at = time.monotonic()
                hits = self.ask_hits()
                if hits is not None and not self.halt:
                    self.found.emit(hits)
            # a node that cannot answer is not asked every second
            wait = {"": 1.0, "down": 3.0}.get(note, 30.0)
            end = time.monotonic() + wait
            while not self.halt and time.monotonic() < end:
                self.msleep(50)


class BinocularPane(QWidget):
    LIVE_CSS = ("QLabel { background: #2e9e4f; color: white; font-weight: bold; "
                "padding: 3px 8px; border-radius: 4px; }")
    WAIT_CSS = ("QLabel { background: #d9822b; color: white; font-weight: bold; "
                "padding: 3px 8px; border-radius: 4px; }")
    TEXT = {"": "Nothing live yet.",
            "old": "This node needs an update to show the live view.",
            "budget": "Daily data budget spent.",
            "down": "Node unreachable.",
            "idle": "Start observing to see the live view."}

    def __init__(self):
        super().__init__()
        self.scope = live.Scope(SPAN_S)
        self.feed = None
        self._old = []
        self._base = None
        self._remote = False
        self._seen = 0.0
        self._note = "idle"
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.state = QLabel("")
        row.addWidget(self.state, 1)
        self.edges = QCheckBox("Hide band edges")
        self.edges.setToolTip("Show only the part of the band the receiver's filter passes.")
        self.edges.setChecked(True)
        self.edges.toggled.connect(self.draw)
        row.addWidget(self.edges)
        self.finds = QCheckBox("Search hits")
        self.finds.setToolTip("Mark the narrow signals the search found in the last "
                              "30 minutes, with their drift.")
        self.finds.toggled.connect(self._finds_toggled)
        row.addWidget(self.finds)
        row.addWidget(QLabel("Integration:"))
        self.secs = QSpinBox()
        self.secs.setRange(1, 60)
        self.secs.setValue(5)
        self.secs.setSuffix(" s")
        self.secs.valueChanged.connect(self.draw)
        row.addWidget(self.secs)
        col.addLayout(row)
        self._stack = QStackedLayout()
        col.addLayout(self._stack, 1)
        self.msg = QLabel(self.TEXT["idle"])
        self.msg.setAlignment(Qt.AlignCenter)
        self._stack.addWidget(self.msg)
        split = QSplitter(Qt.Vertical)
        self.sp_plot = pg.PlotWidget(labels={"left": "dB", "bottom": "MHz"})
        self.sp_curve = self.sp_plot.plot(pen=pg.mkPen("#b06000", width=1))
        self.h_mark = pg.InfiniteLine(H_MHZ, angle=90, movable=False,
                                      pen=pg.mkPen("#8aa", style=Qt.DashLine),
                                      label="H", labelOpts={"position": 0.95, "color": "#688"})
        self.sp_plot.addItem(self.h_mark)
        # what the search found: a ring on the trace, the drift written above it
        self.hit_dots = pg.ScatterPlotItem(size=11, symbol="o", brush=None,
                                           pen=pg.mkPen("#d03030", width=2))
        self.sp_plot.addItem(self.hit_dots)
        self.hit_text = []
        for _ in range(LABELS):
            t = pg.TextItem("", color="#d03030", anchor=(0.5, 1.3))
            t.hide()
            self.sp_plot.addItem(t)
            self.hit_text.append(t)
        self._hits = np.zeros(0, live.HIT)
        self._marks = []                     # (channel shown, find) of the last drawing
        self.wf_plot = pg.PlotWidget(labels={"left": "seconds", "bottom": "MHz"})
        self.wf_img = pg.ImageItem()
        self.wf_img.setColorMap(pg.colormap.get("inferno"))
        self.wf_plot.addItem(self.wf_img)
        self.wf_plot.setXLink(self.sp_plot)
        self.pw_plot = pg.PlotWidget(labels={"left": "band power (dB)", "bottom": "seconds"})
        self.pw_curve = self.pw_plot.plot(pen=pg.mkPen("#1f6fd0", width=1), connect="finite")
        self.pw_plot.setXRange(-SPAN_S, 0, padding=0)
        for w in (self.sp_plot, self.wf_plot, self.pw_plot):
            split.addWidget(w)
        split.setSizes([300, 300, 160])
        self._stack.addWidget(split)
        self._plots = split
        self._span = None
        # the point under the mouse: a dot on it and its numbers beside it
        self._shown = None                   # (MHz, spectrum, waterfall, power times, power)
        self._tips, self._at = {}, {}
        self._text, self._copies = {}, {}    # the readout last shown on a plot; its Copy entry
        for w in (self.sp_plot, self.wf_plot, self.pw_plot):
            tip, dot = QLabel(w), QLabel(w)
            tip.setStyleSheet("background: rgba(255, 255, 255, 235); color: black; "
                              "border: 1px solid #808080; border-radius: 3px; padding: 2px 6px;")
            dot.setFixedSize(9, 9)
            dot.setStyleSheet("background: #d03030; border: 1px solid white; border-radius: 4px;")
            for q in (tip, dot):
                q.setAttribute(Qt.WA_TransparentForMouseEvents)
                q.hide()
            self._tips[w] = (tip, dot)
            w.scene().sigMouseMoved.connect(lambda pos, w=w: self._moved(w, pos))
            w.installEventFilter(self)
            # right click on a point: its readout goes to the clipboard
            menu = w.getPlotItem().vb.menu
            act = self._copies[w] = QAction("Copy", w)
            act.triggered.connect(lambda _=False, w=w: self.copy(w))
            first = menu.actions()[0]
            menu.insertAction(first, act)
            menu.insertSeparator(first)
            menu.aboutToShow.connect(lambda w=w: self._copy_entry(w))
        self.tick = QTimer(self)
        self.tick.timeout.connect(self._label)
        self.tick.start(1000)
        self._label()

    # ---- the feed
    def watch(self, base, remote=False):
        """Follow the node at base (http://host:port), or nothing when base is None."""
        if base == self._base and (base is None or (self.feed and self.feed.isRunning())):
            return
        self.unwatch()
        if base != self._base:
            self.scope = live.Scope(SPAN_S)        # another node: its rows, its clock
            self._span = None
            self._hits = np.zeros(0, live.HIT)
        self._base, self._remote = base, remote
        self._note = "" if base else "idle"
        if base:
            self.feed = LiveFeed(base, self.scope.last)
            self.feed.hits = self.finds.isChecked()
            self.feed.got.connect(self._got)
            self.feed.found.connect(self._found)
            self.feed.note.connect(self._noted)
            self.feed.finished.connect(self._ended)
            self.feed.start()
        self.draw()

    def unwatch(self):
        f, self.feed = self.feed, None
        if f is not None:
            f.halt = True
            if f.isRunning():
                self._old.append(f)          # it ends within its request's timeout

    def pause(self):
        """The tab is not shown: nothing is asked of the node."""
        self.unwatch()

    def close_down(self):
        self.tick.stop()
        self.unwatch()
        for f in list(self._old):
            f.wait(6000)

    def _ended(self):
        f = self.sender()
        if f in self._old:
            self._old.remove(f)

    def _got(self, rows):
        if self.sender() is not self.feed:
            return
        self._seen = time.monotonic()
        if self.scope.add(rows):
            self.draw()

    def _found(self, hits):
        if self.sender() is self.feed:
            self._hits = hits
            self.draw()

    def _finds_toggled(self, on):
        if self.feed is not None:
            self.feed.hits = on
            self.feed._hits_at = 0.0         # asked for at the next row
        self.draw()

    def _noted(self, note):
        if self.sender() is not self.feed:
            return
        if note == "down" and not self._remote:
            note = "idle"                    # this computer's own node is simply not running
        if note != self._note:
            self._note = note
            self.draw()

    # ---- the pictures
    def _label(self):
        sc = self.scope
        fresh = time.monotonic() - self._seen < STALE_S
        if not sc.sig.size or self._note or self._base is None:
            self.state.setText("")
            self.state.setStyleSheet("")
            return
        x = sc.mhz()
        if fresh and sc.kind == live.SIG:
            self.state.setText(f"LIVE    {x[0]:.2f} to {x[-1]:.2f} MHz")
            self.state.setStyleSheet(self.LIVE_CSS)
        elif fresh:
            self.state.setText("OFF THE LINE    taking the reference")
            self.state.setStyleSheet(self.WAIT_CSS)
        else:
            self.state.setText("WAITING    between captures")
            self.state.setStyleSheet(self.WAIT_CSS)

    # ---- the readout under the mouse
    def eventFilter(self, w, e):
        if e.type() == QEvent.Leave and w in self._tips:
            self._at[w] = None
            self._readout(w)
        return False

    def _moved(self, w, pos):
        self._at[w] = pos
        self._readout(w)

    def _copy_entry(self, w):
        text = self._text.get(w)
        self._copies[w].setVisible(bool(text))
        self._copies[w].setText(f"Copy   {text}" if text else "Copy")

    def copy(self, w):
        """The readout last shown on plot w, as one line of text."""
        text = self._text.get(w)
        if text:
            QApplication.clipboard().setText(", ".join(text.split("   ")))

    def pick(self, w, px, py):
        """(x, y, text) of the plotted point nearest a place in plot w, or None."""
        if self._shown is None:
            return None
        x, y, wf, pt, pp = self._shown
        dx = x[1] - x[0]
        c = int(round((px - x[0]) / dx))
        if w is self.pw_plot:
            ok = np.isfinite(pp)
            if not ok.any():
                return None
            i = np.flatnonzero(ok)[np.abs(pt[ok] - px).argmin()]
            if abs(pt[i] - px) > 3.0:
                return None
            return pt[i], pp[i], f"{-pt[i]:.0f} s ago   {pp[i]:.2f} dB"
        if not 0 <= c < x.size:
            return None
        if w is self.sp_plot:
            near = [(abs(k - c), k, h) for k, h in self._marks if abs(k - c) <= 2]
            if near:
                _, k, h = min(near, key=lambda m: m[0])
                ago = max(0, int((time.time() - h["t"]) / 60))
                return x[k], y[k], (f"{h['mhz']:.6f} MHz   {h['drift']:+.2f} Hz/s   "
                                    f"SNR {h['snr']:.0f}   {ago} min ago")
            text = f"{x[c]:.4f} MHz   "
            if x[0] < H_MHZ < x[-1]:
                v = 299792.458 * (H_MHZ - x[c]) / H_MHZ
                text += f"{0.0 if abs(v) < 0.5 else v:.0f} km/s   "
            return x[c], y[c], text + f"{y[c]:.2f} dB"
        r = int(np.floor(py + wf.shape[0]))
        if not 0 <= r < wf.shape[0]:
            return None
        val = f"{wf[r, c]:.2f} dB" if np.isfinite(wf[r, c]) else "no data"
        return x[c], r + 0.5 - wf.shape[0], f"{x[c]:.4f} MHz   {wf.shape[0] - 1 - r} s ago   {val}"

    def _readout(self, w):
        tip, dot = self._tips[w]
        pos, vb = self._at.get(w), w.getPlotItem().vb
        hit = None
        if pos is not None and self._stack.currentWidget() is self._plots \
                and vb.sceneBoundingRect().contains(pos):
            at = vb.mapSceneToView(pos)
            hit = self.pick(w, at.x(), at.y())
        if hit is None:
            tip.hide()
            dot.hide()
            if pos is not None:              # on the plot but on no point: nothing to copy.
                self._text[w] = None         # A mouse that left for the menu keeps its point
            return
        self._text[w] = hit[2]
        p = w.mapFromScene(vb.mapViewToScene(QPointF(float(hit[0]), float(hit[1]))))
        dot.move(p.x() - 4, p.y() - 4)
        tip.setText(hit[2])
        tip.adjustSize()
        tx = p.x() + 12 if p.x() + 12 + tip.width() <= w.width() else p.x() - 12 - tip.width()
        ty = p.y() - 12 - tip.height() if p.y() - 12 - tip.height() >= 0 else p.y() + 12
        tip.move(int(max(0, tx)), int(max(0, ty)))
        for q in (dot, tip):
            q.show()
            q.raise_()

    def draw(self):
        sc = self.scope
        self._label()
        if not sc.sig.size or self._note or self._base is None:
            self.msg.setText(self.TEXT.get(self._note, self.TEXT[""]))
            self._stack.setCurrentWidget(self.msg)
            self._shown = None
            self._marks = []
            for w in self._tips:
                self._readout(w)
            return
        self._stack.setCurrentWidget(self._plots)
        x = sc.mhz()
        y = sc.spectrum(self.secs.value())
        wf = sc.waterfall()
        if self.edges.isChecked():
            a, b = sc.inside()
            x, y, wf = x[a:b], y[a:b] - np.median(y[a:b]), wf[:, a:b]
        self.sp_curve.setData(x, y)
        self._marks = live.marks(self._hits, x) if self.finds.isChecked() else []
        self.hit_dots.setData([x[k] for k, _ in self._marks], [y[k] for k, _ in self._marks])
        named = sorted(self._marks, key=lambda m: -m[1]["snr"])[:LABELS]
        for i, t in enumerate(self.hit_text):
            m = named[i] if i < len(named) else None
            t.setVisible(m is not None)
            if m is not None:
                t.setText(f"{m[1]['drift']:+.2f} Hz/s")
                t.setPos(float(x[m[0]]), float(y[m[0]]))
        seen = wf[np.isfinite(wf)]
        lo, hi = (np.percentile(seen, 5), np.percentile(seen, 99.5)) if seen.size else (0, 1)
        self.wf_img.setImage(np.nan_to_num(wf, nan=lo).T, autoLevels=False, levels=(lo, hi))
        half = (x[1] - x[0]) / 2
        self.wf_img.setRect(x[0] - half, -sc.span, x[-1] - x[0] + 2 * half, sc.span)
        t, p = sc.power()
        self.pw_curve.setData(t, p)
        self._shown = (x, y, wf, t, p)
        span = (float(x[0]), float(x[-1]))
        if span != self._span:
            self._span = span                # only a new tuning resets a zoom
            self.sp_plot.setXRange(span[0], span[1], padding=0)
            self.wf_plot.setYRange(-sc.span, 0, padding=0)
        self.h_mark.setVisible(span[0] < H_MHZ < span[1])
        for w in self._tips:                 # new data under a mouse that did not move
            self._readout(w)
