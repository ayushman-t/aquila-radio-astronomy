# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
# GPL-3.0-or-later: free to use and modify, derived works must stay open.
"""SDR sources. Each one runs the vendor's command line tool and streams raw IQ
through a pipe. Raw IQ is never written to disk. A source knows how to start a
capture of N samples and how to turn one raw frame into complex64.

Adding a device = one small class here. Nothing else in the app changes."""
import contextlib
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

EXTRA_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
              os.path.expanduser("~/.local/bin"))


def which(tool):
    """shutil.which plus the places vendor tools live when the app is started from
    Finder, the Dock or a desktop launcher, which do not inherit the shell PATH.
    A 'tools' folder next to the app (for bundled installers) is checked first."""
    if not tool:
        return None
    exe_dir = os.path.dirname(os.path.abspath(sys.argv[0] or "."))
    dirs = [os.path.join(exe_dir, "tools")]
    if getattr(sys, "frozen", False):
        dirs.append(os.path.join(getattr(sys, "_MEIPASS", exe_dir), "tools"))
    dirs += [os.path.join(d, "hackrf") for d in dirs]    # Windows: it needs its own libusb
    path = os.pathsep.join(dirs + [os.environ.get("PATH", "")] + list(EXTRA_DIRS))
    return shutil.which(tool, path=path)


_tool_job = None


def _bind_to_this_process(proc):
    """Windows: end the SDR tool whenever this process ends, however it ends. A tool left
    behind writes to a dead pipe for ever and holds the radio until a reboot. Done with a
    kill-on-close job object, whose only handle this process owns. Observing goes on
    without it if Windows refuses."""
    global _tool_job
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic),
                    ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.SetInformationJobObject.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD)
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    if _tool_job is None:
        job = k.CreateJobObjectW(None, None)
        if not job:
            return False
        info = Extended()
        info.Basic.LimitFlags = 0x2000                  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return False
        _tool_job = job
    return bool(k.AssignProcessToJobObject(_tool_job, int(proc._handle)))


class _NamedPipe:
    """Server end of a Windows named pipe; the SDR tool writes to its path."""
    PIPE_ACCESS_INBOUND = 0x1
    ERROR_PIPE_CONNECTED = 535
    _count = itertools.count(1)     # id(self) comes back while an old pipe is still closing

    def __init__(self, bufsize):
        import ctypes
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateNamedPipeW.restype = ctypes.c_void_p
        self.k.CreateNamedPipeW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                            ctypes.c_uint32, ctypes.c_void_p)
        self.k.ConnectNamedPipe.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        self.k.CreateFileW.restype = ctypes.c_void_p
        self.k.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                       ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                       ctypes.c_void_p)
        self.k.CloseHandle.argtypes = (ctypes.c_void_p,)
        self.path = rf"\\.\pipe\aquila-{os.getpid()}-{next(self._count)}"
        h = self.k.CreateNamedPipeW(self.path, self.PIPE_ACCESS_INBOUND, 0, 1,
                                    0, bufsize, 0, None)
        if h is None or h == 2 ** 64 - 1:
            raise OSError(ctypes.get_last_error(), "CreateNamedPipe failed")
        self.handle = h
        self.timed_out = False

    def connect(self, proc, give_up=None, limit_s=None):
        """Wait for the tool to open the pipe, then return a binary file object.
        If the tool dies first, the pipe is completed from this side so the
        reader sees a clean end of stream instead of waiting forever. A tool that
        has not opened it when give_up() turns true, or after limit_s, is ended:
        it hangs on the radio, or the node is closing."""
        import ctypes
        import msvcrt
        done = threading.Event()
        ok = [False]
        t0 = time.monotonic()

        def wait():
            r = self.k.ConnectNamedPipe(self.handle, None)
            ok[0] = bool(r) or ctypes.get_last_error() == self.ERROR_PIPE_CONNECTED
            done.set()
        threading.Thread(target=wait, daemon=True).start()
        while not done.wait(0.2):
            late = bool(limit_s) and time.monotonic() - t0 > limit_s
            if late or (give_up is not None and give_up()):
                self.timed_out = self.timed_out or late
                with contextlib.suppress(Exception):
                    proc.kill()
                    proc.wait(timeout=5)
            if proc.poll() is not None:
                GENERIC_WRITE, OPEN_EXISTING = 0x40000000, 3
                c = self.k.CreateFileW(self.path, GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
                done.wait(2.0)
                if c not in (None, 2 ** 64 - 1):
                    self.k.CloseHandle(c)
                break
        fd = msvcrt.open_osfhandle(self.handle, os.O_RDONLY)
        return os.fdopen(fd, "rb", buffering=0)


class Source:
    name = "base"
    label = "base"
    tool = ""
    install = ""
    bytes_per_sample = 4
    raw_format = "int16 IQ interleaved"
    default_rate = 2_500_000
    rates = ()
    preset = {}
    gain_controls = ()      # (key, label, lowest, highest, step), shown in Settings
    fs_baseline_order = 1   # frequency switched baseline: a straight line (see hline)

    @classmethod
    def gains_from(cls, wanted):
        """The gains to use: the preset, with any saved values this receiver has, kept in
        its range. A saved set can belong to another receiver with other stages."""
        out = dict(cls.preset)
        if isinstance(wanted, dict) and wanted.get("for", cls.name) == cls.name:
            for key, _, low, high, _ in cls.gain_controls:
                if isinstance(wanted.get(key), (int, float)):
                    out[key] = min(max(wanted[key], low), high)
        return out

    bias_default = True       # bias tee state while Settings has not been told either way

    @classmethod
    def bias_on(cls, adv):
        """The bias tee as set in Settings, or this receiver's default while it is unset."""
        want = (adv or {}).get("bias_tee")
        return cls.bias_default if want is None else bool(want)

    def __init__(self, cfg):
        self.cfg = cfg
        self.proc = None
        self.stopped = False
        adv = cfg["advanced"]
        self.rate = int(cfg["sample_rate"] or self.default_rate)
        self.center_hz = int(round(cfg["center_mhz"] * 1e6))
        self.bias = self.bias_on(adv)
        self.gain = self.gains_from(adv.get("gain", "preset"))
        # Which physical receiver to open. Two identical RTL-SDRs report the
        # same vendor and product, so without this the tool silently takes
        # index 0 and can capture the wrong radio - for example the one a
        # satellite station is recording with. Empty means "let the tool
        # choose", which keeps single-dongle setups working as before.
        self.device = str(adv.get("device", "") or "").strip()
        self.injector = None
        if adv.get("inject"):
            from .inject import Injectors
            self.injector = Injectors(adv["inject"], self.rate)

    @classmethod
    def available(cls):
        return which(cls.tool) is not None

    def command(self, nsamples):
        raise NotImplementedError

    def start(self, nsamples, frame_samples):
        """Start one capture. stop() can arrive from another thread at any point in here:
        the process is kept in a local name, and nothing is started once stopped."""
        if self.proc is not None:
            self.kill()
        if self.stopped:
            return None
        self.stalled = False
        cmd = self.command(nsamples)
        cmd[0] = which(cmd[0]) or cmd[0]
        errf = self.errf = tempfile.TemporaryFile()
        bufsize = frame_samples * self.bytes_per_sample * 4
        try:
            if sys.platform != "win32":
                proc = self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf,
                                                    bufsize=bufsize)
            else:
                # The Windows builds of the vendor tools leave stdout in text mode, so a
                # stream sent to "-" grows a 0x0D before every 0x0A byte and the IQ pairs
                # drift out of step. A named pipe is opened as a file, in binary mode.
                pipe = _NamedPipe(bufsize)
                cmd = [pipe.path if a in ("-", "/dev/stdout") else a for a in cmd]
                proc = self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                                    stderr=errf,
                                                    creationflags=subprocess.CREATE_NO_WINDOW)
                with contextlib.suppress(Exception):
                    _bind_to_this_process(proc)
                proc.stdout = pipe.connect(proc, lambda: self.stopped, self.STALL_S)
                self.stalled = pipe.timed_out   # the tool never got as far as its output
        except (OSError, ValueError):
            if self.stopped:
                return None                     # the stop closed the tool's error file
            raise
        if self.stopped:
            # stopped while the tool was being launched: the stop may have found no
            # process to end yet, and this one must not keep the radio
            with contextlib.suppress(Exception):
                proc.kill()
                proc.wait(timeout=5)
            with contextlib.suppress(Exception):
                proc.stdout.close()
            if self.proc is proc:
                self.proc = None
            return None
        return proc

    def samples(self, raw):
        s = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        return s[0::2] + 1j * s[1::2]

    def to_complex(self, raw):
        z = self.samples(raw)
        if self.injector is not None:
            z = self.injector.apply(z, self.center_hz, getattr(self, "input_rms", None))
        return z

    STALL_S = 20.0      # no samples this long: the tool is alive but the radio is not

    def frames(self, frame_samples):
        """Yield raw frames of frame_samples until the tool stops. A tool that hangs
        (USB stall, radio pulled without the tool exiting) is killed, which ends the
        pipe, so the caller sees an early end instead of waiting forever."""
        need = frame_samples * self.bytes_per_sample
        buf = bytearray()
        proc = self.proc
        if proc is None:
            return                              # stopped before or while it started
        out = proc.stdout
        last = [time.monotonic()]
        done = threading.Event()

        def watch():
            while not done.wait(1.0):
                if proc.poll() is not None or proc is not self.proc:
                    return                      # finished, or a newer capture took over
                if time.monotonic() - last[0] > self.STALL_S:
                    self.stalled = True
                    with contextlib.suppress(Exception):
                        proc.kill()
                    return
        threading.Thread(target=watch, daemon=True).start()
        try:
            while True:
                while len(buf) < need:
                    try:
                        chunk = out.read(need - len(buf))
                    except (OSError, ValueError):
                        if proc is self.proc:
                            raise
                        return                  # stopped: the pipe went with the tool
                    if not chunk:
                        return
                    last[0] = time.monotonic()
                    buf.extend(chunk)
                yield bytes(buf[:need])
                del buf[:need]
                last[0] = time.monotonic()      # time spent by the caller is not a stall
        finally:
            done.set()

    def finish(self):
        p = self.proc
        if p is None:
            return ""
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
            with contextlib.suppress(Exception):
                p.wait(timeout=5)
        with contextlib.suppress(Exception):
            p.stdout.read()
        try:
            self.errf.seek(0)
            err = self.errf.read().decode(errors="replace")
            self.errf.close()
        except Exception:
            err = ""
        self.proc = None
        if getattr(self, "stalled", False):
            self.stalled = False
            err = f"no samples for {self.STALL_S:.0f} s, tool stopped. " + err
        return err

    def stop(self):
        """End the capture and start no other: the node is closing. Safe from another
        thread or a signal handler, also while start() is running."""
        self.stopped = True
        self.kill()

    def kill(self):
        proc = self.proc
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
                proc.wait(timeout=5)
            self.proc = None
        errf = getattr(self, "errf", None)
        if errf is not None:
            with contextlib.suppress(Exception):
                errf.close()
            self.errf = None


class Airspy(Source):
    """airspy_rx, INT16 IQ. Mini: 3 or 6 Msps. R2: 2.5 or 10 Msps."""
    name = "airspy"
    label = "Airspy (Mini, R2)"
    tool = "airspy_rx"
    install = "airspy host tools (airspy_rx)"
    default_rate = 3_000_000
    rates = (2_500_000, 3_000_000, 6_000_000, 10_000_000)
    preset = {"lna": 14, "mixer": 15, "vga": 15}   # maximum, LNA range is 0-14
    gain_controls = (("lna", "LNA", 0, 14, 1), ("mixer", "Mixer", 0, 15, 1),
                     ("vga", "VGA", 0, 15, 1))

    def command(self, nsamples):
        g = self.gain
        # /dev/stdout is the path proven on the Pi nodes; "-" is what Windows builds accept
        out = "-" if sys.platform == "win32" else "/dev/stdout"
        return [self.tool, "-r", out, "-f", "%.6f" % (self.center_hz / 1e6),
                "-a", str(self.rate), "-t", "2", "-b", "1" if self.bias else "0",
                "-l", str(g["lna"]), "-m", str(g["mixer"]), "-v", str(g["vga"]),
                "-n", str(nsamples)]


class HydraSDR(Airspy):
    """hydrasdr_rx, same flags as airspy_rx. LNA max is 14. The RFOne is
    Airspy-compatible (same USB id and library), so airspy_rx drives it too:
    that is how the Windows node ran it. Either tool will do."""
    name = "hydrasdr"
    label = "HydraSDR"
    tool = "hydrasdr_rx"
    alt_tools = ("airspy_rx",)
    install = "hydrasdr_rx or airspy_rx"

    @classmethod
    def found_tool(cls):
        for t in (cls.tool,) + cls.alt_tools:
            if which(t):
                return t
        return None

    @classmethod
    def available(cls):
        return cls.found_tool() is not None

    def command(self, nsamples):
        cmd = super().command(nsamples)
        cmd[0] = self.found_tool() or self.tool
        return cmd
    default_rate = 5_000_000
    rates = (2_500_000, 5_000_000, 10_000_000)
    preset = {"lna": 14, "mixer": 15, "vga": 15}


class RtlSdr(Source):
    """rtl_sdr, UINT8 IQ. The bias tee is set with rtl_biast before each start, on or
    off: the dongle keeps the last state until it is unplugged."""
    name = "rtlsdr"
    label = "RTL-SDR"
    tool = "rtl_sdr"
    install = "rtl-sdr tools (rtl_sdr)"
    bytes_per_sample = 2
    raw_format = "uint8 IQ interleaved"
    default_rate = 2_400_000
    rates = (1_024_000, 2_048_000, 2_400_000, 2_560_000, 3_200_000)
    preset = {"gain": 49.6}   # maximum tuner gain, dB
    # off until asked for: many RTL dongles feed a shorted antenna or have no bias tee
    bias_default = False
    gain_controls = (("gain", "Gain dB", 0, 49.6, 0.1),)

    def device_args(self):
        """`-d` naming this receiver, or nothing when it was not pinned.

        librtlsdr takes either an index or a serial here. A serial is the only
        safe choice when two dongles of the same model are attached, because
        the index depends on USB enumeration order and can change between
        boots or replugs.
        """
        return ["-d", self.device] if self.device else []

    def command(self, nsamples):
        biast = which("rtl_biast")
        if biast:
            subprocess.run([biast, "-b", "1" if self.bias else "0"]
                           + self.device_args(),
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # rtl_sdr counts the bytes to read in 32 bits: asked for 2^31 samples or more it
        # wraps round to a short run (15 minutes at 2.4 Msps ended after 5 seconds, which
        # left the live view blank between two blocks)
        n = min(int(nsamples), (2 ** 32 - 1) // 2)
        return [self.tool] + self.device_args() + [
                "-f", str(self.center_hz), "-s", str(self.rate),
                "-g", str(self.gain["gain"]), "-n", str(n), "-"]

    def samples(self, raw):
        s = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 127.5
        return s[0::2] + 1j * s[1::2]


class HackRF(Source):
    """hackrf_transfer, INT8 IQ."""
    name = "hackrf"
    label = "HackRF"
    tool = "hackrf_transfer"
    install = "hackrf tools (hackrf_transfer)"
    bytes_per_sample = 2
    raw_format = "int8 IQ interleaved"
    default_rate = 5_000_000
    rates = (2_000_000, 4_000_000, 5_000_000, 8_000_000, 10_000_000, 20_000_000)
    preset = {"amp": 1, "lna": 40, "vga": 62}   # maximum
    gain_controls = (("amp", "Amp", 0, 1, 1), ("lna", "LNA", 0, 40, 8), ("vga", "VGA", 0, 62, 2))

    def command(self, nsamples):
        g = self.gain
        return [self.tool, "-r", "-", "-f", str(self.center_hz), "-s", str(self.rate),
                "-a", str(g["amp"]), "-p", "1" if self.bias else "0",
                "-l", str(g["lna"]), "-g", str(g["vga"]), "-n", str(nsamples)]

    def samples(self, raw):
        s = np.frombuffer(raw, dtype=np.int8).astype(np.float32)
        return s[0::2] + 1j * s[1::2]


class Synthetic(Source):
    """No hardware. Gaussian noise plus one drifting tone, for tests and demos.
    Pretends to be INT16 IQ so the rest of the chain is exercised unchanged."""
    name = "synthetic"
    label = "Synthetic (no hardware, test signal)"
    tool = ""
    default_rate = 250_000
    rates = (250_000, 1_000_000)
    preset = {}

    def __init__(self, cfg, tone_offset_hz=5000.0, drift_hz_s=0.2, tone_amp=0.2, seed=1):
        super().__init__(cfg)
        self.tone_offset = tone_offset_hz
        self.drift = drift_hz_s
        self.amp = tone_amp
        self.rng = np.random.default_rng(seed)
        self.t = 0
        self.phase = 0.0

    @classmethod
    def available(cls):
        return True

    def start(self, nsamples, frame_samples):
        self.remaining = 0 if self.stopped else int(nsamples)
        self.frame = int(frame_samples)
        self.proc = None
        return self

    def frames(self, frame_samples):
        self.frame = int(frame_samples)
        while True:
            fr = self.read_frame()
            if fr is None:
                return
            yield fr

    def read_frame(self):
        if self.remaining <= 0:
            return None
        n = self.frame
        self.remaining -= n
        t = (self.t + np.arange(n)) / self.rate
        self.t += n
        f = self.tone_offset + self.drift * t
        ph = self.phase + 2 * np.pi * np.cumsum(f) / self.rate
        self.phase = float(ph[-1] % (2 * np.pi))
        tone = self.amp * np.exp(1j * ph)
        iq = tone + (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))
        iq16 = np.empty(2 * n, dtype=np.int16)
        iq16[0::2] = np.clip(iq.real * 2000, -32000, 32000)
        iq16[1::2] = np.clip(iq.imag * 2000, -32000, 32000)
        return iq16.tobytes()

    def finish(self):
        return ""

    def kill(self):
        self.remaining = 0


class VendorLib(Source):
    """A receiver with no capture tool of its own, read through its maker's library by
    aquila/vendor_rx.py as its own process, int16 IQ.

    The four receivers above keep their own tools and never come through here. These
    are written from the libraries' documentation: until one has been run on the real
    receiver its label says untested."""
    tool = ""
    lib = ""                    # the key of its library in vendor_rx.LIBS
    bias_default = False        # not measured hardware: no voltage on the coax until asked

    @classmethod
    def available(cls):
        from . import vendor_rx
        return vendor_rx.lib_path(cls.lib) is not None

    def command(self, nsamples):
        cmd = vendor_cmd(self.lib) + ["rx", "--freq", str(self.center_hz),
                                      "--rate", str(self.rate), "--n", str(nsamples),
                                      "--bias", "1" if self.bias else "0", "--out", "-"]
        if self.device:
            cmd += ["--dev", self.device]
        for k, v in self.gain.items():
            cmd += ["--gain", f"{k}={v:g}"]
        return cmd

    def finish(self):
        err = super().finish()
        for line in err.splitlines():
            if line.startswith("gains set: "):
                # what the library reports, so Check and the file headers show that
                got = {}
                for item in line[len("gains set: "):].split(","):
                    k, _, v = item.strip().partition("=")
                    with contextlib.suppress(ValueError):
                        got[k] = float(v)
                if got:
                    self.gain = got
        return err


def vendor_pick(plugged):
    """The first receiver among those plugged in that is read through its maker's
    library and has that library installed, or None. Auto comes here only after the
    receivers with their own tools."""
    return next((n for n in plugged if n in SOURCES and issubclass(SOURCES[n], VendorLib)
                 and SOURCES[n].available()), None)


def vendor_cmd(lib):
    """The start of the command line that runs vendor_rx for one receiver. A frozen app
    is its own interpreter and takes a verb; a normal install runs the module, with the
    package's own folder last on the path so a checkout that was never installed still
    imports."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "vendor-rx", lib]
    code = ("import sys; sys.path.append(sys.argv.pop(1)); from aquila import vendor_rx; "
            "sys.exit(vendor_rx.main(sys.argv[1:]))")
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable, "-c", code, pkg_root, lib]


class Pluto(VendorLib):
    """ADALM-Pluto through libiio. One gain, 12 bit. Below 2.1 Msps it needs a filter
    loaded, so the rates start above that; USB 2 carries about 5 Msps."""
    name = lib = "pluto"
    label = "ADALM-Pluto (untested)"
    install = "libiio"
    default_rate = 2_500_000
    rates = (2_500_000, 3_000_000, 4_000_000, 5_000_000)
    preset = {"gain": 73}       # the top at this frequency is read from the receiver
    gain_controls = (("gain", "Gain dB", 0, 73, 1),)
    fs_baseline_order = 2       # its switched baseline is a bowl


class BladeRF(VendorLib):
    """bladeRF through libbladeRF. Full gain sets every stage to its top by name; a
    lower figure is shared out between the stages by the library."""
    name = lib = "bladerf"
    label = "bladeRF (untested)"
    install = "bladeRF software"
    default_rate = 5_000_000
    rates = (2_500_000, 5_000_000, 8_000_000, 10_000_000, 20_000_000)
    preset = {"gain": 66}
    gain_controls = (("gain", "Gain dB", 0, 66, 1),)


class LimeSDR(VendorLib):
    """LimeSDR (USB, Mini) through LimeSuite, which has one combined gain."""
    name = lib = "limesdr"
    label = "LimeSDR (untested)"
    install = "LimeSuite"
    default_rate = 5_000_000
    rates = (2_500_000, 5_000_000, 10_000_000, 20_000_000)
    preset = {"gain": 73}
    gain_controls = (("gain", "Gain dB", 0, 73, 1),)


class SDRplay(VendorLib):
    """SDRplay RSP through the maker's API (version 3). Its gains are reductions: LNA
    step 0 and IF reduction 20 dB are the most gain. How many LNA steps there are
    depends on the model."""
    name = lib = "sdrplay"
    label = "SDRplay RSP (untested)"
    install = "SDRplay API"
    default_rate = 6_000_000
    rates = (2_000_000, 2_500_000, 3_000_000, 4_000_000, 5_000_000, 6_000_000, 8_000_000,
             10_000_000)
    preset = {"lna": 0, "if": 20}
    gain_controls = (("lna", "LNA reduction step", 0, 27, 1),
                     ("if", "IF reduction dB", 20, 59, 1))
    gain_tip = ("These are reductions: lowest is the default and gives the most gain. "
                "Max LNA step depends on your model (e.g. 7 for RSP1B, up to 27 for RSPdx). "
                "Raise it if a strong signal overdrives the receiver. "
                "Takes effect when observing is next started.")



SOURCES = {c.name: c for c in (Airspy, HydraSDR, RtlSdr, HackRF, SDRplay, Pluto, BladeRF,
                               LimeSDR, Synthetic)}

# not among the tools Auto tries one by one: a receiver read through its maker's library
# is taken by Auto only when it is seen plugged in and none of those answered
NOT_AUTO = ("synthetic", "sdrplay", "pluto", "bladerf", "limesdr")


def detect():
    """Names of SDR tools found on this machine, hardware ones first."""
    return [n for n, c in SOURCES.items() if n not in NOT_AUTO and c.available()]


# USB vendor:product of each receiver. Airspy and HydraSDR share an id; the product
# string tells them apart.
USB_IDS = {("1d50", "60a1"): ("airspy", "hydrasdr"), ("0bda", "2838"): ("rtlsdr",),
           ("0bda", "2832"): ("rtlsdr",), ("1d50", "6089"): ("hackrf",),
           ("0456", "b673"): ("pluto",), ("2cf0", "5246"): ("bladerf",),
           ("1d50", "6066"): ("bladerf",),
           ("2cf0", "5250"): ("bladerf",), ("1d50", "6108"): ("limesdr",),
           ("0403", "601f"): ("limesdr",), ("1df7", "2500"): ("sdrplay",),
           ("1df7", "3000"): ("sdrplay",), ("1df7", "3010"): ("sdrplay",),
           ("1df7", "3020"): ("sdrplay",), ("1df7", "3030"): ("sdrplay",),
           ("1df7", "3050"): ("sdrplay",), ("1df7", "3060"): ("sdrplay",)}


def usb_devices():
    """(vendor, product, description) of every USB device present, lower case hex.
    Linux reads sysfs; macOS and Windows ask the system (a second or two)."""
    out = []
    try:
        if sys.platform.startswith("linux"):
            root = "/sys/bus/usb/devices"
            try:
                entries = os.listdir(root)
            except OSError:
                return _usb_devices_lsusb()     # a snap may not read sysfs: ask lsusb
            for d in entries:
                p = os.path.join(root, d)
                try:
                    with open(os.path.join(p, "idVendor")) as f:
                        vid = f.read().strip().lower()
                    with open(os.path.join(p, "idProduct")) as f:
                        pid = f.read().strip().lower()
                except OSError:
                    continue
                text = ""
                for k in ("manufacturer", "product"):
                    with contextlib.suppress(OSError), open(os.path.join(p, k)) as f:
                        text += f.read().strip() + " "
                out.append((vid, pid, text.strip()))
        elif sys.platform == "darwin":
            import json
            r = subprocess.run(["system_profiler", "SPUSBDataType", "-json"],
                               capture_output=True, text=True, timeout=15)
            def walk(items):
                for it in items or []:
                    vid, pid = it.get("vendor_id", ""), it.get("product_id", "")
                    if vid and pid:
                        out.append((vid.lower().replace("0x", "")[:4].rjust(4, "0"),
                                    pid.lower().replace("0x", "")[:4].rjust(4, "0"),
                                    f"{it.get('manufacturer', '')} {it.get('_name', '')}".strip()))
                    walk(it.get("_items"))
            walk(json.loads(r.stdout or "{}").get("SPUSBDataType"))
        elif sys.platform == "win32":
            import json
            import re
            cmd = ("Get-PnpDevice -PresentOnly | Where-Object {$_.InstanceId -like 'USB\\VID_*'} "
                   "| Select-Object InstanceId,FriendlyName | ConvertTo-Json -Compress")
            r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                               capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            items = json.loads(r.stdout or "[]")
            for it in items if isinstance(items, list) else [items]:
                m = re.search(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})",
                              it.get("InstanceId", ""))
                if m:
                    out.append((m.group(1).lower(), m.group(2).lower(),
                                it.get("FriendlyName") or ""))
    except Exception:
        pass
    return out


def _usb_devices_lsusb():
    """(vid, pid, text) from lsusb, for a sandbox that cannot read sysfs. lsusb names
    come from the usb.ids table, so an Airspy and a HydraSDR read the same; the
    airspy tool's firmware line tells them apart."""
    import re
    out = []
    try:
        r = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return out
    for m in re.finditer(r"ID ([0-9a-f]{4}):([0-9a-f]{4})\s*(.*)", r.stdout):
        vid, pid, text = m.group(1), m.group(2), m.group(3).strip()
        if (vid, pid) == ("1d50", "60a1"):
            text = _airspy_firmware() or text
        out.append((vid, pid, text))
    return out


def _airspy_info():
    """What airspy_info prints, or nothing: the tool is missing, or the receiver is in
    use and cannot be opened."""
    tool = which("airspy_info")
    if not tool:
        return ""
    try:
        r = subprocess.run([tool], capture_output=True, text=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout or ""


def _airspy_firmware():
    """The firmware line from airspy_info ("HydraSDR RFOne v1.0.0" or "AirSpy ...")."""
    for line in _airspy_info().splitlines():
        if "Firmware" in line:
            return line.split(":", 1)[-1].strip()
    return ""


def airspy_rates():
    """The sample rates the plugged in Airspy or HydraSDR lists for itself, in Hz, lowest
    first. Empty when it cannot be asked. A Mini lists 3 and 6 Msps, an R2 2.5 and 10."""
    import re
    out = set()
    for m in re.finditer(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*MSPS\s*$", _airspy_info(), re.M | re.I):
        out.add(int(round(float(m.group(1)) * 1e6)))
    return sorted(out)


def nearest_rate(want, rates):
    """want when the receiver lists it (or lists nothing), else its closest rate."""
    if not rates or want in rates:
        return want
    return min(rates, key=lambda r: (abs(r - want), r))


def rtl_devices():
    """(index, serial) of every RTL-SDR the rtl_sdr tool sees, in the tool's own order.
    It is asked for a receiver that does not exist, so it lists them and opens none."""
    import re
    tool = which("rtl_sdr")
    if not tool:
        return []
    try:
        r = subprocess.run([tool, "-d", "aquila-list-only", "-"], capture_output=True,
                           text=True, errors="replace", timeout=15,
                           stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    text = (r.stderr or "") + "\n" + (r.stdout if isinstance(r.stdout, str) else "")
    return [(int(m.group(1)), m.group(2).strip())
            for m in re.finditer(r"^\s*(\d+):\s.*\bSN:[ \t]*(.*)$", text, re.M)]


def _reads_as_index(serial, count):
    """True when rtl_sdr would take this serial for a device number: it tries a number
    first (decimal, octal with a leading 0, or 0x hex) and only then the serials."""
    s = serial.strip().lower()
    try:
        if s.startswith(("0x", "+0x", "-0x")):
            v = int(s, 16)
        elif s.lstrip("+-").startswith("0") and len(s.lstrip("+-")) > 1:
            v = int(s, 8)
        else:
            v = int(s, 10)
    except ValueError:
        return False
    return 0 <= v < count


def rtl_choices(units):
    """(label, what to pass as -d) for each RTL-SDR, for a list to pick from. The serial
    is passed when it names one receiver only, since it survives a replug; otherwise
    the number."""
    serials = [s for _, s in units]
    out = []
    for i, s in units:
        by_serial = bool(s) and serials.count(s) == 1 and not _reads_as_index(s, len(units))
        out.append((f"RTL-SDR #{i + 1}" + (f" (serial {s})" if s else ""),
                    s if by_serial else str(i)))
    return out


def match_usb(devices):
    """Source names whose hardware is in the USB device list, in SOURCES order."""
    found = set()
    for vid, pid, text in devices:
        names = USB_IDS.get((vid, pid))
        if not names:
            continue
        if len(names) > 1:
            found.add("hydrasdr" if "hydra" in text.lower() else names[0])
        else:
            found.add(names[0])
    return [n for n in SOURCES if n in found]


def attached():
    """Names of receivers plugged in right now (empty when none, or when the platform
    could not be asked)."""
    return match_usb(usb_devices())

def sdrplay_models():
    """Returns the list of connected SDRplay model names (e.g. ['RSP1B'])."""
    if not SDRplay.available():
        return []
    try:
        r = subprocess.run(vendor_cmd("sdrplay") + ["find"], capture_output=True,
                           text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        import json
        return [d.get("label", "") for d in json.loads(r.stdout or "[]")]
    except Exception:
        return []


def choices():
    """(name, label, available, install hint) for every source, for a settings list."""
    # a receiver read through its maker's library is listed once that library is here
    return [(n, c.label, ok, c.install) for n, c in SOURCES.items()
            for ok in [c.available()] if ok or not issubclass(c, VendorLib)]


def probe(cfg, seconds=0.5):
    """Open the chosen SDR for a moment. Returns (ok, message) without touching disk."""
    try:
        src = make(cfg)
    except RuntimeError as e:
        return False, str(e)
    n = max(int(src.rate * seconds), 65536)
    try:
        src.start(n, 65536)
        got = 0
        last = None
        for fr in src.frames(65536):
            got += len(fr)
            last = fr
            if got >= n * src.bytes_per_sample // 2:
                break
        with contextlib.suppress(Exception):
            src.proc.kill()
        err = src.finish()
        src.kill()
    except Exception as e:
        src.kill()
        return False, f"{src.label}: {e}"
    if got == 0:
        msg = f"{src.label}: no samples. {err.strip()[-160:] or 'no output from the tool'}"
        if sys.platform == "win32" and src.name in attached():
            # seen on the USB bus but the tool cannot open it: the Windows driver is missing
            msg += ("\n\nThe receiver is plugged in but Windows has not given it the WinUSB "
                    "driver. Run Zadig once (zadig.akeo.ie), pick this device in its list, "
                    "choose WinUSB and press Install, then unplug and replug it.")
        return False, msg
    g = ", ".join(f"{k} {v}" for k, v in src.gain.items()) or "default"
    msg = (f"{src.label} OK: {src.rate / 1e6:g} Msps at {src.center_hz / 1e6:.3f} MHz, "
           f"gains {g}, bias tee {'on' if src.bias else 'off'}")
    if last is not None:
        from .dsp import WEAK_INPUT_COUNTS, WEAK_INPUT_TEXT, input_rms
        rms = input_rms(src.to_complex(last))
        msg += f", noise {rms:.1f} counts"
        if rms < WEAK_INPUT_COUNTS:
            msg += ".\n\nWarning: " + WEAK_INPUT_TEXT.format(rms)
    return True, msg


def make(cfg):
    name = cfg.get("sdr", "auto")
    if name == "auto":
        found = detect()
        answered = False
        if found:
            name = found[0]
            if len(found) > 1:
                # several tool sets installed: use the first one with a radio actually on it
                for n in found:
                    if probe(dict(cfg, sdr=n), seconds=0.2)[0]:
                        name = n
                        answered = True
                        break
        if not answered:
            # none of those answered, or the only one was not asked: a receiver read
            # through its maker's library is taken when it is the one plugged in
            plugged = attached()
            other = None if found and name in plugged else vendor_pick(plugged)
            if other:
                name = other
            elif not found:
                raise RuntimeError("no SDR tool found "
                                   "(airspy_rx, hydrasdr_rx, rtl_sdr, hackrf_transfer)")
    if name not in SOURCES:
        raise RuntimeError(f"unknown sdr '{name}'")
    if name == "airspy":
        # the same tool drives both, but not at the same rates: a HydraSDR refuses the
        # Airspy default, and an R2 does not list the Mini's
        plugged = attached()
        if "hydrasdr" in plugged and "airspy" not in plugged:
            name = "hydrasdr"
            gain = cfg["advanced"].get("gain")
            if isinstance(gain, dict) and gain.get("for") == "airspy":
                # the gains set on the Airspy page are meant for this receiver: same stages
                cfg = dict(cfg, advanced=dict(cfg["advanced"], gain=dict(gain, **{"for": name})))
        elif "airspy" in plugged and not cfg.get("sample_rate"):
            rate = nearest_rate(Airspy.default_rate, airspy_rates())
            if rate != Airspy.default_rate:
                cfg = dict(cfg, sample_rate=rate)
    cls = SOURCES[name]
    if not cls.available():
        if issubclass(cls, VendorLib):
            raise RuntimeError(f"{cls.label} needs {cls.install} installed")
        raise RuntimeError(f"{name} needs '{cls.tool}' on PATH")
    return cls(cfg)
