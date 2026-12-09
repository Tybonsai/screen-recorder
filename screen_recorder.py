"""
Screen Recorder - record any monitor in high quality at up to 60 fps.

Capture uses Windows Graphics Capture (via FFmpeg's gfxcapture source) and
encoding runs on your graphics card (NVIDIA NVENC, AMD AMF or Intel Quick Sync),
falling back to the CPU (x264) if no GPU encoder works.

Requirements: Windows 10 2004+ / Windows 11, Python 3.10+, Pillow,
FFmpeg 8.0 or newer on PATH (or in ./ffmpeg/bin/ffmpeg.exe).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Per-monitor DPI awareness so monitor sizes/positions are real pixels.
# Must happen before any window (Tk) is created.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from PIL import Image, ImageGrab, ImageTk
except ImportError:  # pragma: no cover - shown to the user at startup
    Image = ImageGrab = ImageTk = None

try:
    import audio_capture
    from audio_capture import SAMPLE_RATE
except Exception:  # numpy missing etc. -> video-only
    audio_capture = None
    SAMPLE_RATE = 48000

APP_NAME = "Screen Recorder"
HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "settings.json"
CREATE_NO_WINDOW = 0x08000000
HOTKEY_TEXT = "Ctrl+Alt+R"

# ----------------------------------------------------------------- theme ---
BG = "#15171c"
PANEL = "#1f222a"
PANEL_HOVER = "#262a33"
FIELD = "#2a2e38"
FG = "#e9ebf1"
MUTED = "#9299a8"
ACCENT = "#4f8cff"
RED = "#ef4452"
RED_HOVER = "#ff5a67"
GREY_BTN = "#343946"
GREY_BTN_HOVER = "#3f4553"
GREEN = "#3ecf8e"
FONT = "Segoe UI"

# ------------------------------------------------------- encoder catalogue ---
CODEC_LABELS = {
    "h264": "MP4 · H.264  (plays everywhere)",
    "hevc": "MP4 · HEVC / H.265  (smaller files)",
    "av1": "MP4 · AV1  (smallest files)",
}
QUALITY_LABELS = ["Good (smaller files)", "High", "Maximum (large files)"]
FPS_CHOICES = ["60", "30"]

# vendor key -> (display name, {codec: ffmpeg encoder})
VENDORS = {
    "nvenc": ("NVIDIA GPU (NVENC)", {"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"}),
    "amf": ("AMD GPU (AMF)", {"h264": "h264_amf", "hevc": "hevc_amf"}),
    "qsv": ("Intel GPU (Quick Sync)", {"h264": "h264_qsv", "hevc": "hevc_qsv"}),
    "cpu": ("CPU (x264)", {"h264": "libx264"}),
}


@dataclass
class Encoder:
    vendor: str
    adapter: int
    codecs: list[str]

    @property
    def label(self) -> str:
        return VENDORS[self.vendor][0]


@dataclass
class Monitor:
    handle: int
    device: str
    x: int
    y: int
    width: int
    height: int
    primary: bool
    name: str = ""
    hz: float = 0.0
    number: int = 0

    @property
    def title(self) -> str:
        return f"Monitor {self.number}" + ("  ·  Primary" if self.primary else "")

    @property
    def detail(self) -> str:
        parts = []
        if self.name:
            parts.append(self.name)
        parts.append(f"{self.width}×{self.height}")
        if self.hz:
            parts.append(f"{round(self.hz)} Hz")
        return "  ·  ".join(parts)


# ============================================================ Win32 helpers ==
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


_MonitorEnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)
user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), _MonitorEnumProc, wt.LPARAM]
user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]


# --- QueryDisplayConfig, used only to get friendly monitor names + refresh rate
class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class _PathSource(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("statusFlags", ctypes.c_uint32)]


class _Rational(ctypes.Structure):
    _fields_ = [("Numerator", ctypes.c_uint32), ("Denominator", ctypes.c_uint32)]


class _PathTarget(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshRate", _Rational),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", wt.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class _PathInfo(ctypes.Structure):
    _fields_ = [("sourceInfo", _PathSource), ("targetInfo", _PathTarget), ("flags", ctypes.c_uint32)]


class _ModeInfo(ctypes.Structure):
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32), ("adapterId", _LUID),
                ("data", ctypes.c_uint64 * 6)]


class _DevInfoHeader(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", _LUID),
                ("id", ctypes.c_uint32)]


class _SourceName(ctypes.Structure):
    _fields_ = [("header", _DevInfoHeader), ("viewGdiDeviceName", wt.WCHAR * 32)]


class _TargetName(ctypes.Structure):
    _fields_ = [("header", _DevInfoHeader), ("flags", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("edidManufactureId", ctypes.c_uint16),
                ("edidProductCodeId", ctypes.c_uint16), ("connectorInstance", ctypes.c_uint32),
                ("monitorFriendlyDeviceName", wt.WCHAR * 64), ("monitorDevicePath", wt.WCHAR * 128)]


def _display_names() -> dict[str, tuple[str, float]]:
    """Map GDI device name (\\\\.\\DISPLAY1) -> (friendly monitor name, refresh Hz)."""
    out: dict[str, tuple[str, float]] = {}
    try:
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        if user32.GetDisplayConfigBufferSizes(2, ctypes.byref(n_paths), ctypes.byref(n_modes)):
            return out
        paths = (_PathInfo * n_paths.value)()
        modes = (_ModeInfo * n_modes.value)()
        if user32.QueryDisplayConfig(2, ctypes.byref(n_paths), paths, ctypes.byref(n_modes), modes, None):
            return out
        for p in paths[: n_paths.value]:
            src = _SourceName()
            src.header.type, src.header.size = 1, ctypes.sizeof(_SourceName)
            src.header.adapterId, src.header.id = p.sourceInfo.adapterId, p.sourceInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(src)):
                continue
            tgt = _TargetName()
            tgt.header.type, tgt.header.size = 2, ctypes.sizeof(_TargetName)
            tgt.header.adapterId, tgt.header.id = p.targetInfo.adapterId, p.targetInfo.id
            name = ""
            if not user32.DisplayConfigGetDeviceInfo(ctypes.byref(tgt)):
                name = tgt.monitorFriendlyDeviceName.strip()
            rr = p.targetInfo.refreshRate
            hz = rr.Numerator / rr.Denominator if rr.Denominator else 0.0
            out[src.viewGdiDeviceName] = (name, hz)
    except Exception:
        pass
    return out


def list_monitors() -> list[Monitor]:
    found: list[Monitor] = []

    def _cb(hmon, _hdc, _rect, _lp):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            found.append(Monitor(int(hmon), info.szDevice, r.left, r.top, r.right - r.left,
                                 r.bottom - r.top, bool(info.dwFlags & 1)))
        return True

    user32.EnumDisplayMonitors(None, None, _MonitorEnumProc(_cb), 0)
    names = _display_names()
    found.sort(key=lambda m: (m.x, m.y))
    for i, m in enumerate(found, 1):
        m.number = i
        m.name, m.hz = names.get(m.device, ("", 0.0))
    return found


def gpu_names() -> list[str]:
    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [("cb", wt.DWORD), ("DeviceName", wt.WCHAR * 32), ("DeviceString", wt.WCHAR * 128),
                    ("StateFlags", wt.DWORD), ("DeviceID", wt.WCHAR * 128), ("DeviceKey", wt.WCHAR * 128)]

    names, i = set(), 0
    while True:
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(dd)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
            break
        names.add(dd.DeviceString)
        i += 1
    return sorted(names)


def videos_folder() -> Path:
    try:
        class GUID(ctypes.Structure):
            _fields_ = [("d1", wt.DWORD), ("d2", wt.WORD), ("d3", wt.WORD), ("d4", ctypes.c_ubyte * 8)]

        folder_id = GUID(0x18989B1D, 0x99B5, 0x455B,
                         (ctypes.c_ubyte * 8)(0x84, 0x1C, 0xAB, 0x7C, 0x74, 0xE4, 0xDD, 0xFC))
        p = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(p)) == 0:
            path = p.value
            ctypes.windll.ole32.CoTaskMemFree(p)
            return Path(path)
    except Exception:
        pass
    return Path.home() / "Videos"


class _KillOnCloseJob:
    """Windows job object: if this app dies, FFmpeg is stopped with it."""

    def __init__(self):
        self.handle = None
        try:
            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("a", "b", "c", "d", "e", "f")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
                            ("SchedulingClass", wt.DWORD)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            kernel32.CreateJobObjectW.restype = wt.HANDLE
            kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
            kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
            job = kernel32.CreateJobObjectW(None, None)
            info = EXTENDED()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if job and kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self.handle = job
        except Exception:
            self.handle = None

    def add(self, proc: subprocess.Popen):
        if self.handle:
            try:
                kernel32.AssignProcessToJobObject(self.handle, int(proc._handle))
            except Exception:
                pass


JOB = _KillOnCloseJob()


def start_hotkey_thread(events: queue.Queue):
    """Global Ctrl+Alt+R hotkey -> ('hotkey',) events."""

    def run():
        MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x2, 0x4000, 0x0312
        if not user32.RegisterHotKey(None, 1, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, ord("R")):
            events.put(("hotkey_unavailable",))
            return
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                events.put(("hotkey",))

    threading.Thread(target=run, daemon=True, name="hotkey").start()


# ================================================================ FFmpeg ====
def find_ffmpeg() -> str | None:
    for candidate in (HERE / "ffmpeg" / "bin" / "ffmpeg.exe", HERE / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffmpeg")


def _run(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                          creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)


def encoder_options(vendor: str, codec: str, quality: int, fps: int) -> list[str]:
    gop = ["-g", str(fps * 2)]
    if vendor == "nvenc":
        cq = ([34, 28, 22] if codec == "av1" else [26, 21, 17])[quality]
        return ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-spatial-aq", "1"] + gop
    if vendor == "amf":
        qp = str([26, 21, 17][quality])
        opts = ["-quality", "quality", "-rc", "cqp", "-qp_i", qp, "-qp_p", qp]
        if codec == "h264":
            opts += ["-qp_b", qp]
        return opts + gop
    if vendor == "qsv":
        return ["-preset", "medium", "-global_quality", str([27, 22, 18][quality])] + gop
    return ["-preset", "veryfast", "-crf", str([24, 20, 16][quality])] + gop


def video_filter(vendor: str, hmonitor: int, fps: int, cursor: bool) -> str:
    src = (f"gfxcapture=hmonitor={hmonitor}:max_framerate={fps}:capture_cursor={int(cursor)}"
           f":width=-2:height=-2")
    if vendor == "nvenc":
        # Frames stay on the GPU. NVENC converts RGB->YUV itself using BT.601
        # limited range (measured), so tag the stream accordingly.
        return src + ",setparams=range=tv:colorspace=bt470bg:color_primaries=bt709:color_trc=bt709"
    pix = "yuv420p" if vendor == "cpu" else "nv12"
    return (src + ",hwdownload,format=bgra,scale=out_color_matrix=bt709:out_range=tv"
            f",format={pix},setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709")


def build_command(ffmpeg: str, enc: Encoder, codec: str, hmonitor: int, fps: int, quality: int,
                  cursor: bool, output: str | None, frame_times: bool = False) -> list[str]:
    vf = video_filter(enc.vendor, hmonitor, fps, cursor)
    if frame_times:
        # Log every captured frame's timestamp; Recording uses it to work out the exact
        # moment video frame 0 was captured, which the audio is aligned to.
        vf += ",showinfo=checksum=0"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "info" if frame_times else "error", "-stats",
           "-stats_period", "0.5", "-init_hw_device", f"d3d11va=gpu:{enc.adapter}", "-filter_hw_device", "gpu",
           "-filter_complex", vf, "-c:v", VENDORS[enc.vendor][1][codec]]
    cmd += encoder_options(enc.vendor, codec, quality, fps)
    cmd += ["-fps_mode", "cfr", "-r", str(fps)]
    if output is None:  # capability test
        cmd += ["-frames:v", "3", "-f", "null", "-"]
    else:
        # Encoded video is piped to a second FFmpeg that writes the MP4 (see Recording).
        cmd += ["-f", "nut", "pipe:1"]
    return cmd


def build_mux_command(ffmpeg: str, output: str, audio_pipe: str | None = None) -> list[str]:
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "nut", "-i", "pipe:0"]
    if audio_pipe:
        cmd += ["-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "2",
                "-i", audio_pipe, "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-c", "copy"]
    # hybrid_fragmented: the file stays playable even if recording is cut off
    # (crash / power loss) and becomes a normal MP4 when stopped properly.
    return cmd + ["-movflags", "+hybrid_fragmented", "-y", output]


def detect_encoder(ffmpeg: str, hmonitor: int, progress) -> Encoder:
    filters = _run([ffmpeg, "-hide_banner", "-filters"]).stdout
    if "gfxcapture" not in filters:
        raise RuntimeError("Your FFmpeg is too old (it has no 'gfxcapture'). Install FFmpeg 8.0 or newer.")
    encoders = _run([ffmpeg, "-hide_banner", "-encoders"]).stdout

    def works(vendor: str, codec: str, adapter: int) -> bool:
        if VENDORS[vendor][1].get(codec) not in encoders:
            return False
        cmd = build_command(ffmpeg, Encoder(vendor, adapter, [codec]), codec, hmonitor, 60, 1, True, None)
        try:
            result = _run(cmd)
        except subprocess.TimeoutExpired:
            return False
        # FFmpeg's gfxcapture occasionally crashes while shutting down after a very short
        # capture, so judge by whether frames were actually encoded, not the exit code.
        return result.returncode == 0 or re.search(r"frame=\s*[1-9]", result.stderr) is not None

    for vendor in ("nvenc", "amf", "qsv", "cpu"):
        progress(f"Checking {VENDORS[vendor][0]}…")
        for adapter in range(4):
            if works(vendor, "h264", adapter):
                codecs = ["h264"] + [c for c in ("hevc", "av1") if c in VENDORS[vendor][1]
                                     and works(vendor, c, adapter)]
                return Encoder(vendor, adapter, codecs)
    raise RuntimeError("No working video encoder was found.")


class Recording:
    """A running recording: two FFmpeg processes (+ optional audio capture).

    capture: grabs the monitor and encodes on the GPU, streams NUT to a pipe
    muxer:   copies that stream into the final MP4 (and encodes the audio to AAC)
    audio:   AudioRecorder captures sound in-process and streams it to the muxer
             through a named pipe, aligned to video frame 0

    FFmpeg's gfxcapture source sometimes crashes while shutting down. Because the MP4
    is written by the separate muxer, such a crash just ends its input and the MP4 is
    still finalized with every frame that was captured.
    """

    def __init__(self, capture_cmd: list[str], mux_cmd: list[str], path: Path, audio=None):
        self.path = path
        self.audio = audio
        self.started = time.monotonic()
        self.stop_ns: int | None = None
        self.monitor: Monitor | None = None
        self.stats: dict[str, str] = {}
        self.log: deque[str] = deque(maxlen=40)
        if audio:
            audio.start()  # creates the named pipe the muxer will read from
        try:
            self.mux = subprocess.Popen(mux_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)
        except Exception:
            if audio:
                audio.finish()
            raise
        JOB.add(self.mux)
        try:
            self.proc = subprocess.Popen(capture_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)
        except Exception:
            self.mux.kill()
            if audio:
                audio.finish()
            raise
        JOB.add(self.proc)
        # Relay video capture -> muxer through an unbounded in-memory queue, so the capture
        # never stalls while the muxer is briefly busy (e.g. waiting for the first audio).
        self._video_q: queue.Queue = queue.Queue()
        threading.Thread(target=self._relay_in, daemon=True).start()
        self._relay_done = threading.Thread(target=self._relay_out, daemon=True)
        self._relay_done.start()
        threading.Thread(target=self._read_stderr, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(self.mux,), daemon=True).start()

    def _read_stderr(self, proc: subprocess.Popen):
        buf = b""
        while True:
            chunk = proc.stderr.read1(65536)
            if not chunk:
                break
            received = time.perf_counter_ns()
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]", buf)
            for line in lines:
                self._handle(line.decode(errors="replace").strip(), received)
        self._handle(buf.decode(errors="replace").strip(), time.perf_counter_ns())

    def _relay_in(self):
        while True:
            chunk = self.proc.stdout.read1(1 << 20)
            self._video_q.put(chunk)
            if not chunk:
                break

    def _relay_out(self):
        broken = False
        while True:
            chunk = self._video_q.get()
            if not chunk:
                break
            if not broken:
                try:
                    self.mux.stdin.write(chunk)
                except OSError:
                    broken = True  # muxer died; keep draining so the capture is not blocked
        try:
            self.mux.stdin.close()
        except OSError:
            pass

    def running(self) -> bool:
        return self.proc.poll() is None and self.mux.poll() is None

    def wait(self, timeout: float) -> int:
        """Wait for everything to finish; returns the muxer's exit code (0 = MP4 finalized)."""
        deadline = time.monotonic() + timeout
        try:
            # Windows only delivers a frame when the screen changes, and FFmpeg waits for one
            # more frame before it exits. The app flickers a pixel to provide it; if that
            # doesn't help (e.g. a fullscreen app covers it) stop the capture process. The
            # muxer still finalizes the file; a static screen loses nothing visible.
            self.proc.wait(timeout=3 if self.stop_ns else max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.audio:  # finish audio before the muxer needs it
            # End the audio with the last video frame - but never before Stop was pressed, so
            # sound over a static screen (no new frames) right up to Stop is kept.
            end = self.audio.video_end_ns() or time.perf_counter_ns()
            if self.stop_ns:
                end = max(end, self.stop_ns)
            self.audio.finish(min(end, time.perf_counter_ns()))
        self._relay_done.join(max(0.1, deadline - time.monotonic()))
        try:
            self.mux.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.mux.kill()
            self.mux.wait()
        return self.mux.returncode

    _SHOWINFO_PTS = re.compile(r"pts_time:\s*(-?[\d.]+)")
    _ANSI = re.compile(r"\[[0-9;]*[A-Za-z]")

    def _handle(self, line: str, received: int = 0):
        line = self._ANSI.sub("", line).strip()  # FFmpeg prefixes lines with "erase line" codes
        if not line:
            return
        if line.startswith("[Parsed_showinfo"):
            m = self._SHOWINFO_PTS.search(line)
            if m and self.audio:
                self.audio.observe_frame(received, float(m[1]))
        elif line.startswith("frame="):
            self.stats = dict(re.findall(r"(\w+)=\s*(\S+)", line))
        else:
            self.log.append(line)

    def elapsed(self) -> float:
        t = self.stats.get("time", "")
        m = re.match(r"(\d+):(\d+):([\d.]+)", t)
        if m:
            return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
        return 0.0

    def stop(self):
        self.stop_ns = time.perf_counter_ns()
        try:
            self.proc.stdin.write(b"q")
            self.proc.stdin.flush()
        except OSError:
            pass


# ============================================================== settings ===
def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data: dict):
    try:
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def fmt_time(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# ==================================================================== UI ===
class HoverButton(tk.Label):
    """Flat button that looks the same on every Windows theme."""

    def __init__(self, master, text, command, bg, hover, fg="white", font=None, padx=16, pady=8, **kw):
        super().__init__(master, text=text, bg=bg, fg=fg, font=font or (FONT, 10), padx=padx, pady=pady,
                         cursor="hand2", **kw)
        self._bg, self._hover, self.command, self.enabled = bg, hover, command, True
        self.bind("<Enter>", lambda e: self.enabled and super(HoverButton, self).configure(bg=self._hover))
        self.bind("<Leave>", lambda e: super(HoverButton, self).configure(bg=self._bg))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())

    def set_colors(self, bg, hover):
        self._bg, self._hover = bg, hover
        self.configure(bg=bg)

    def set_enabled(self, enabled: bool):
        self.enabled = enabled
        self.configure(fg="white" if enabled else MUTED, cursor="hand2" if enabled else "arrow")


class App:
    THUMB_W = 260
    THUMB_H = 150

    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.settings = load_settings()
        self.ffmpeg = find_ffmpeg()
        self.encoder: Encoder | None = None
        self.monitors: list[Monitor] = []
        self.selected_device: str | None = self.settings.get("monitor")
        self.cards: list[dict] = []
        self.rec: Recording | None = None
        self.state = "idle"  # idle | starting | recording | saving
        self.minimized_for_recording = False
        self.closing = False
        self.last_file: Path | None = None
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)

        self._build_ui()
        self.refresh_monitors()
        self.load_audio_devices()
        start_hotkey_thread(self.events)
        self._start_detection()
        self.root.after(100, self._poll)
        self.root.after(3000, self._auto_refresh)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------- layout --
    def _px(self, v: float) -> int:
        return int(v * self.scale)

    def _build_ui(self):
        r = self.root
        r.title(APP_NAME)
        r.configure(bg=BG)
        r.minsize(self._px(640), self._px(560))

        style = ttk.Style(r)
        style.theme_use("clam")
        style.configure("Dark.TCombobox", fieldbackground=FIELD, background=FIELD, foreground=FG,
                        arrowcolor=FG, bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD,
                        padding=self._px(5))
        style.map("Dark.TCombobox",
                  fieldbackground=[("readonly", FIELD), ("disabled", PANEL)],
                  foreground=[("readonly", FG), ("disabled", MUTED)],
                  selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)],
                  background=[("active", PANEL_HOVER)])
        r.option_add("*TCombobox*Listbox.background", FIELD)
        r.option_add("*TCombobox*Listbox.foreground", FG)
        r.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        r.option_add("*TCombobox*Listbox.font", (FONT, 10))
        style.configure("Dark.TCheckbutton", background=BG, foreground=FG, font=(FONT, 10),
                        indicatorbackground=FIELD, indicatorforeground=FG, focuscolor=BG)
        style.map("Dark.TCheckbutton", background=[("active", BG)],
                  indicatorbackground=[("selected", ACCENT), ("active", PANEL_HOVER)])

        pad = self._px(20)
        outer = tk.Frame(r, bg=BG)
        outer.pack(fill="both", expand=True, padx=pad, pady=(pad, self._px(10)))

        # Header
        head = tk.Frame(outer, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text=APP_NAME, bg=BG, fg=FG, font=(FONT, 18, "bold")).pack(side="left")
        HoverButton(head, "↻  Refresh", self.refresh_all, GREY_BTN, GREY_BTN_HOVER,
                    font=(FONT, 9), padx=10, pady=4).pack(side="right")
        tk.Label(outer, text="Pick a monitor, then press Start recording.", bg=BG, fg=MUTED,
                 font=(FONT, 10)).pack(anchor="w", pady=(0, self._px(12)))

        # Monitors
        self._section(outer, "MONITOR TO RECORD")
        self.cards_frame = tk.Frame(outer, bg=BG)
        self.cards_frame.pack(fill="x", pady=(0, self._px(14)))

        # Settings
        self._section(outer, "SETTINGS")
        grid = tk.Frame(outer, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)

        self.quality_var = tk.StringVar(value=QUALITY_LABELS[self.settings.get("quality", 1)])
        self.codec_var = tk.StringVar(value="Detecting your graphics card…")
        self.fps_var = tk.StringVar(value=str(self.settings.get("fps", 60)))
        self.cursor_var = tk.BooleanVar(value=self.settings.get("cursor", True))
        self.minimize_var = tk.BooleanVar(value=self.settings.get("minimize", True))
        self.folder_var = tk.StringVar(value=self.settings.get("folder") or
                                       str(videos_folder() / "Screen Recordings"))

        self.quality_box = self._combo(grid, 0, "Quality", self.quality_var, QUALITY_LABELS)
        self.codec_box = self._combo(grid, 1, "Format", self.codec_var, [])
        self.codec_box.configure(state="disabled")
        self.fps_box = self._combo(grid, 2, "Frame rate", self.fps_var, FPS_CHOICES, suffix="fps")

        # Audio rows: [x] enable   [device ▾]   level meter
        self.audio_devices: dict = {"render": [], "capture": [], "default_render": None, "default_capture": None}
        self.sys_audio_var = tk.BooleanVar(value=self.settings.get("sys_audio", True))
        self.mic_var = tk.BooleanVar(value=self.settings.get("mic", False))
        self.sys_dev_var = tk.StringVar(value="Loading devices…")
        self.mic_dev_var = tk.StringVar(value="Loading devices…")
        self.sys_dev_box, self.sys_meter = self._audio_row(grid, 3, "Computer sound", self.sys_audio_var,
                                                           self.sys_dev_var)
        self.mic_dev_box, self.mic_meter = self._audio_row(grid, 4, "Microphone", self.mic_var, self.mic_dev_var)
        if audio_capture is None:
            for var, box in ((self.sys_audio_var, self.sys_dev_box), (self.mic_var, self.mic_dev_box)):
                var.set(False)
                box.configure(state="disabled", values=[])
            self.sys_dev_var.set("Audio needs numpy:  python -m pip install numpy")
            self.mic_dev_var.set("Audio needs numpy:  python -m pip install numpy")

        checks = tk.Frame(outer, bg=BG)
        checks.pack(fill="x", pady=(self._px(6), 0))
        ttk.Checkbutton(checks, text="Record mouse cursor", variable=self.cursor_var,
                        style="Dark.TCheckbutton", command=self._save).pack(side="left")
        ttk.Checkbutton(checks, text="Minimize this window while recording", variable=self.minimize_var,
                        style="Dark.TCheckbutton", command=self._save).pack(side="left", padx=(self._px(18), 0))

        # Save location
        self._section(outer, "SAVE RECORDINGS TO", top=self._px(14))
        row = tk.Frame(outer, bg=BG)
        row.pack(fill="x")
        tk.Label(row, textvariable=self.folder_var, bg=FIELD, fg=FG, font=(FONT, 10), anchor="w",
                 padx=self._px(8), pady=self._px(5)).pack(side="left", fill="x", expand=True)
        HoverButton(row, "Change…", self.choose_folder, GREY_BTN, GREY_BTN_HOVER, font=(FONT, 9),
                    padx=10, pady=5).pack(side="left", padx=(self._px(8), 0))
        HoverButton(row, "Open folder", self.open_folder, GREY_BTN, GREY_BTN_HOVER, font=(FONT, 9),
                    padx=10, pady=5).pack(side="left", padx=(self._px(6), 0))

        # Record button + live info
        rec_row = tk.Frame(outer, bg=BG)
        rec_row.pack(fill="x", pady=(self._px(22), self._px(6)))
        self.rec_btn = HoverButton(rec_row, "●   Start recording", self.toggle, RED, RED_HOVER,
                                   font=(FONT, 14, "bold"), padx=28, pady=12)
        self.rec_btn.pack(side="left")
        self.rec_btn.set_enabled(False)
        info = tk.Frame(rec_row, bg=BG)
        info.pack(side="left", padx=(self._px(18), 0))
        self.timer_lbl = tk.Label(info, text="00:00:00", bg=BG, fg=MUTED, font=("Consolas", 20))
        self.timer_lbl.pack(anchor="w")
        self.live_lbl = tk.Label(info, text=f"Hotkey: {HOTKEY_TEXT} starts / stops from anywhere",
                                 bg=BG, fg=MUTED, font=(FONT, 9))
        self.live_lbl.pack(anchor="w")

        # Status bar
        bar = tk.Frame(r, bg=PANEL)
        bar.pack(fill="x", side="bottom")
        self.status_lbl = tk.Label(bar, text="", bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="w",
                                   padx=self._px(12), pady=self._px(6))
        self.status_lbl.pack(side="left", fill="x", expand=True)
        self.show_btn = HoverButton(bar, "Show in folder", self.show_last, PANEL, PANEL_HOVER,
                                    fg=ACCENT, font=(FONT, 9), padx=10, pady=4)
        self.play_btn = HoverButton(bar, "▶ Play last recording", self.play_last, PANEL, PANEL_HOVER,
                                    fg=ACCENT, font=(FONT, 9), padx=10, pady=4)

    def _section(self, parent, text, top=0):
        tk.Label(parent, text=text, bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack(
            anchor="w", pady=(top, self._px(6)))

    def _combo(self, parent, row, label, var, values, suffix=""):
        tk.Label(parent, text=label, bg=BG, fg=FG, font=(FONT, 10)).grid(
            row=row, column=0, sticky="w", pady=self._px(3), padx=(0, self._px(14)))
        box = ttk.Combobox(parent, textvariable=var, values=values, state="readonly",
                           style="Dark.TCombobox", font=(FONT, 10), width=38)
        box.grid(row=row, column=1, sticky="w", pady=self._px(3))
        box.bind("<<ComboboxSelected>>", lambda e: (box.selection_clear(), self._save()))
        if suffix:
            tk.Label(parent, text=suffix, bg=BG, fg=MUTED, font=(FONT, 10)).grid(
                row=row, column=1, sticky="w", padx=(self._px(70), 0))
            box.configure(width=5)
        return box

    def _audio_row(self, parent, row, label, enabled_var, device_var):
        tk.Label(parent, text=label, bg=BG, fg=FG, font=(FONT, 10)).grid(
            row=row, column=0, sticky="w", pady=self._px(3), padx=(0, self._px(14)))
        cell = tk.Frame(parent, bg=BG)
        cell.grid(row=row, column=1, sticky="w", pady=self._px(3))
        box = ttk.Combobox(cell, textvariable=device_var, values=[], state="readonly",
                           style="Dark.TCombobox", font=(FONT, 10), width=44)

        def toggled():
            box.configure(state="readonly" if enabled_var.get() and box.cget("values") else "disabled")
            self._save()

        ttk.Checkbutton(cell, variable=enabled_var, style="Dark.TCheckbutton", command=toggled).pack(side="left")
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda e: (box.selection_clear(), self._save()))
        box._toggled = toggled  # re-applied after devices load
        meter = tk.Canvas(cell, width=self._px(70), height=self._px(8), bg=FIELD, highlightthickness=0)
        meter.pack(side="left", padx=(self._px(10), 0))
        meter.create_rectangle(0, 0, 0, self._px(8), fill=GREEN, width=0, tags="bar")
        return box, meter

    # -------------------------------------------------------------- audio --
    DEFAULT_PREFIX = "Default: "

    def refresh_all(self):
        self.refresh_monitors()
        self.load_audio_devices()

    def load_audio_devices(self):
        if audio_capture is None or self.state != "idle":
            return

        def work():
            self.events.put(("audio_devices", audio_capture.list_devices()))

        threading.Thread(target=work, daemon=True).start()

    def _device_choices(self, kind: str) -> list[str]:
        devs = self.audio_devices.get(kind, [])
        default_id = self.audio_devices.get("default_" + kind)
        default_name = next((n for i, n in devs if i == default_id), "")
        return [self.DEFAULT_PREFIX + default_name] + [n for _, n in devs]

    def _set_audio_devices(self, devices: dict):
        self.audio_devices = devices
        for kind, var, box, key in (("render", self.sys_dev_var, self.sys_dev_box, "sys_audio_device"),
                                    ("capture", self.mic_dev_var, self.mic_dev_box, "mic_device")):
            choices = self._device_choices(kind) if devices.get(kind) else []
            box.configure(values=choices)
            saved = self.settings.get(key)
            name = next((n for i, n in devices.get(kind, []) if i == saved), None) if saved else None
            if not choices:
                var.set("No devices found")
            else:
                var.set(name if name else choices[0])
            box._toggled()

    def _selected_device_id(self, kind: str, var: tk.StringVar) -> str | None:
        """None means 'whatever Windows' default device is'."""
        label = var.get()
        if label.startswith(self.DEFAULT_PREFIX):
            return None
        return next((i for i, n in self.audio_devices.get(kind, []) if n == label), None)

    def _update_meters(self):
        levels = self.rec.audio.levels() if self.rec and self.rec.audio else {}
        for meter, key in ((self.sys_meter, "Computer sound"), (self.mic_meter, "Microphone")):
            peak = levels.get(key, 0.0)
            db = 20 * __import__("math").log10(peak) if peak > 1e-6 else -120
            frac = max(0.0, min(1.0, (db + 50) / 50))  # -50 dB .. 0 dB
            w = int(meter.winfo_width() * frac)
            meter.coords("bar", 0, 0, w, meter.winfo_height())
            meter.itemconfigure("bar", fill=RED if peak >= 0.98 else GREEN)

    # ----------------------------------------------------------- monitors --
    def refresh_monitors(self):
        if self.state != "idle":
            return
        try:
            mons = list_monitors()
        except Exception:
            mons = []
        signature = [(m.handle, m.device, m.x, m.y, m.width, m.height) for m in mons]
        old = [(m.handle, m.device, m.x, m.y, m.width, m.height) for m in self.monitors]
        self.monitors = mons
        if not any(m.device == self.selected_device for m in mons):
            prim = next((m for m in mons if m.primary), mons[0] if mons else None)
            self.selected_device = prim.device if prim else None
        if signature != old or not self.cards:
            self._build_cards()
        self._update_thumbnails()
        self._highlight_selected()

    def _build_cards(self):
        for w in self.cards_frame.winfo_children():
            w.destroy()
        self.cards = []
        tw, th = self._px(self.THUMB_W), self._px(self.THUMB_H)
        for m in self.monitors:
            card = tk.Frame(self.cards_frame, bg=PANEL, highlightthickness=self._px(2),
                            highlightbackground=PANEL, cursor="hand2", padx=self._px(10), pady=self._px(10))
            card.pack(side="left", padx=(0, self._px(12)))
            img_lbl = tk.Label(card, bg="#000000", width=tw, height=min(th, int(tw * m.height / m.width)))
            img_lbl.pack()
            title = tk.Label(card, text=m.title, bg=PANEL, fg=FG, font=(FONT, 10, "bold"), anchor="w")
            title.pack(fill="x", pady=(self._px(8), 0))
            detail = tk.Label(card, text=m.detail, bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="w")
            detail.pack(fill="x")
            for w in (card, img_lbl, title, detail):
                w.bind("<Button-1>", lambda e, dev=m.device: self.select_monitor(dev))
                w.bind("<Enter>", lambda e, c=card: self._card_hover(c, True))
                w.bind("<Leave>", lambda e, c=card: self._card_hover(c, False))
            self.cards.append({"monitor": m, "frame": card, "img": img_lbl, "labels": (title, detail),
                               "photo": None})
        if not self.monitors:
            tk.Label(self.cards_frame, text="No monitors found.", bg=BG, fg=MUTED).pack(anchor="w")

    def _card_hover(self, card, on):
        bg = PANEL_HOVER if on else PANEL
        card.configure(bg=bg)
        for c in self.cards:
            if c["frame"] is card:
                for lbl in c["labels"]:
                    lbl.configure(bg=bg)

    def _update_thumbnails(self):
        if not self.cards or ImageGrab is None:
            return
        try:
            shot = ImageGrab.grab(all_screens=True)
        except Exception:
            return
        vx = min(m.x for m in self.monitors)
        vy = min(m.y for m in self.monitors)
        tw, th = self._px(self.THUMB_W), self._px(self.THUMB_H)
        for c in self.cards:
            m = c["monitor"]
            crop = shot.crop((m.x - vx, m.y - vy, m.x - vx + m.width, m.y - vy + m.height))
            crop.thumbnail((tw, th), Image.LANCZOS)
            c["photo"] = ImageTk.PhotoImage(crop)
            c["img"].configure(image=c["photo"], width=crop.width, height=crop.height)

    def _highlight_selected(self):
        for c in self.cards:
            sel = c["monitor"].device == self.selected_device
            c["frame"].configure(highlightbackground=ACCENT if sel else PANEL,
                                 highlightcolor=ACCENT if sel else PANEL)

    def select_monitor(self, device: str):
        if self.state != "idle":
            return
        self.selected_device = device
        self._highlight_selected()
        self._save()

    def _auto_refresh(self):
        if self.state == "idle" and self.root.state() != "iconic":
            self.refresh_monitors()
        self.root.after(3000, self._auto_refresh)

    # ---------------------------------------------------------- detection --
    def _start_detection(self):
        if ImageGrab is None:
            self._fatal("Pillow is not installed.\n\nRun:  python -m pip install pillow")
            return
        if not self.ffmpeg:
            self._fatal("FFmpeg was not found.\n\nInstall it with:\n    winget install Gyan.FFmpeg\n\n"
                        "then restart Screen Recorder.")
            return
        prim = next((m for m in self.monitors if m.primary), self.monitors[0] if self.monitors else None)
        if prim is None:
            self._fatal("No monitors were found.")
            return

        try:
            ff_stat = os.stat(self.ffmpeg)
            cache_key = f"{self.ffmpeg}|{ff_stat.st_size}|{int(ff_stat.st_mtime)}|{'|'.join(gpu_names())}"
        except OSError:
            cache_key = ""
        cached = self.settings.get("encoder_cache") or {}
        if cache_key and cached.get("key") == cache_key:
            try:
                self._set_encoder(Encoder(cached["vendor"], int(cached["adapter"]), list(cached["codecs"])))
                return
            except Exception:
                pass

        self.status("Checking your graphics card for the best encoder (one-time, a few seconds)…")

        def work():
            try:
                enc = detect_encoder(self.ffmpeg, prim.handle,
                                     lambda msg: self.events.put(("status", msg)))
                self.events.put(("encoder", enc, cache_key))
            except Exception as e:  # noqa: BLE001
                self.events.put(("fatal", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _set_encoder(self, enc: Encoder, cache_key: str | None = None):
        self.encoder = enc
        if cache_key:
            self.settings["encoder_cache"] = {"key": cache_key, "vendor": enc.vendor, "adapter": enc.adapter,
                                              "codecs": enc.codecs}
            save_settings(self.settings)
        labels = [CODEC_LABELS[c] for c in enc.codecs]
        self.codec_box.configure(values=labels, state="readonly")
        wanted = self.settings.get("codec", "h264")
        self.codec_var.set(CODEC_LABELS[wanted] if wanted in enc.codecs else labels[0])
        self.rec_btn.set_enabled(True)
        self.status(f"Ready  ·  encoding on {enc.label}")

    def _fatal(self, msg: str):
        self.status("Can't record: " + msg.splitlines()[0])
        self.rec_btn.set_enabled(False)
        messagebox.showerror(APP_NAME, msg, parent=self.root)

    # ---------------------------------------------------------- recording --
    def _current_codec(self) -> str:
        for k, v in CODEC_LABELS.items():
            if v == self.codec_var.get():
                return k
        return "h264"

    def toggle(self):
        if self.state == "idle":
            self.start()
        elif self.state == "recording":
            self.stop()

    def start(self):
        if self.state != "idle" or not self.encoder:
            return
        mons = list_monitors()
        mon = next((m for m in mons if m.device == self.selected_device), None)
        if mon is None:
            messagebox.showwarning(APP_NAME, "That monitor isn't connected anymore. Pick another one.",
                                   parent=self.root)
            self.refresh_monitors()
            return
        folder = Path(self.folder_var.get())
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Can't use the save folder:\n{e}", parent=self.root)
            return
        path = folder / datetime.now().strftime("Recording %Y-%m-%d %H-%M-%S.mp4")
        fps = int(self.fps_var.get())
        sources = []
        if audio_capture is not None:
            if self.sys_audio_var.get() and self.audio_devices.get("render"):
                sources.append(("Computer sound", self._selected_device_id("render", self.sys_dev_var), True))
            if self.mic_var.get() and self.audio_devices.get("capture"):
                sources.append(("Microphone", self._selected_device_id("capture", self.mic_dev_var), False))
        cmd = build_command(self.ffmpeg, self.encoder, self._current_codec(), mon.handle, fps,
                            QUALITY_LABELS.index(self.quality_var.get()), self.cursor_var.get(), str(path),
                            frame_times=bool(sources))
        self._save()
        self.state = "starting"
        self.rec_btn.set_enabled(False)
        self.minimized_for_recording = bool(self.minimize_var.get())
        if self.minimized_for_recording:
            self.root.iconify()
            # give the window time to animate away so it isn't in the first frames
            self.root.after(450, lambda: self._launch(cmd, path, mon, sources))
        else:
            self._launch(cmd, path, mon, sources)

    def _launch(self, cmd, path, mon, sources):
        try:
            audio = audio_capture.AudioRecorder(sources) if sources else None
            mux = build_mux_command(self.ffmpeg, str(path), audio.pipe_name if audio else None)
            self.rec = Recording(cmd, mux, path, audio)
            self.rec.monitor = mon
        except Exception as e:  # noqa: BLE001
            self.state = "idle"
            self.rec_btn.set_enabled(True)
            self.root.deiconify()
            messagebox.showerror(APP_NAME, f"Couldn't start FFmpeg:\n{e}", parent=self.root)
            return
        self.state = "recording"
        self.rec_btn.configure(text="■   Stop recording")
        self.rec_btn.set_colors(GREY_BTN, GREY_BTN_HOVER)
        self.rec_btn.set_enabled(True)
        self.timer_lbl.configure(fg=RED)
        self.status(f"Recording {mon.title.split('  ·')[0]} ({mon.width}×{mon.height})  →  {path.name}")
        for c in self.cards:
            if c["monitor"].device != mon.device:
                c["frame"].configure(highlightbackground=PANEL)

    def stop(self):
        if self.state != "recording" or not self.rec:
            return
        self.state = "saving"
        self.rec_btn.configure(text="Saving…")
        self.rec_btn.set_enabled(False)
        self.status("Finishing the video file…")
        rec = self.rec
        rec.stop()
        self._nudge_monitor(rec.monitor)

        self._wait_for(rec, unexpected=False)

    def _nudge_monitor(self, mon: Monitor | None):
        """Flicker a 2x2 px spot in the monitor's corner for a moment.

        Windows Graphics Capture only produces a frame when the screen changes; FFmpeg
        needs one more frame to finish. On a static screen this makes stopping instant.
        """
        if mon is None:
            return
        try:
            w = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.geometry(f"2x2+{mon.x + mon.width - 2}+{mon.y + mon.height - 2}")

            def tick(i=0):
                if i >= 10:
                    w.destroy()
                    return
                w.configure(bg="#000000" if i % 2 else "#101010")
                self.root.after(40, lambda: tick(i + 1))

            tick()
        except Exception:
            pass

    def _wait_for(self, rec: Recording, unexpected: bool):
        def wait():
            self.events.put(("finished", rec, rec.wait(timeout=180), unexpected))

        threading.Thread(target=wait, daemon=True).start()

    def _finished(self, rec: Recording, rc: int, unexpected: bool):
        self.state = "idle"
        self.rec = None
        self.root.title(APP_NAME)
        self.rec_btn.configure(text="●   Start recording")
        self.rec_btn.set_colors(RED, RED_HOVER)
        self.rec_btn.set_enabled(True)
        self.timer_lbl.configure(fg=MUTED)
        self._update_meters()
        self.live_lbl.configure(text=f"Hotkey: {HOTKEY_TEXT} starts / stops from anywhere")
        if self.minimized_for_recording or unexpected:
            self.root.deiconify()
            self.root.lift()
        self._highlight_selected()

        ok = rec.path.exists() and rec.path.stat().st_size > 0
        if ok and (rc == 0 or not unexpected):
            self.last_file = rec.path
            self.status(f"Saved  ·  {rec.path.name}  ·  {fmt_size(rec.path.stat().st_size)}", GREEN)
            self.play_btn.pack(side="right", padx=(0, self._px(6)))
            self.show_btn.pack(side="right")
            return
        details = "\n".join(list(rec.log)[-12:]) or f"FFmpeg exited with code {rc}."
        if time.monotonic() - rec.started < 5:
            # Failed straight away: forget the cached encoder choice so it is re-detected next launch.
            self.settings.pop("encoder_cache", None)
            save_settings(self.settings)
        if ok:
            self.last_file = rec.path
            self.status(f"Recording stopped unexpectedly – partial video kept: {rec.path.name}", RED)
        else:
            self.status("Recording failed.", RED)
            try:
                rec.path.unlink(missing_ok=True)
            except OSError:
                pass
        messagebox.showerror(APP_NAME, f"The recording stopped unexpectedly.\n\n{details}", parent=self.root)

    # ------------------------------------------------------------ helpers --
    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "hotkey":
                    self.toggle()
                elif kind == "hotkey_unavailable":
                    self.live_lbl.configure(text=f"({HOTKEY_TEXT} is used by another app – hotkey off)")
                elif kind == "status":
                    self.status(ev[1])
                elif kind == "encoder":
                    self._set_encoder(ev[1], ev[2])
                elif kind == "audio_devices":
                    self._set_audio_devices(ev[1])
                elif kind == "fatal":
                    self._fatal(ev[1])
                elif kind == "finished":
                    self._finished(ev[1], ev[2], ev[3])
        except queue.Empty:
            pass

        if self.state == "recording" and self.rec:
            if not self.rec.running():
                self.state = "saving"
                self.status("Recording stopped unexpectedly – saving what was captured…", RED)
                self._wait_for(self.rec, unexpected=True)
            else:
                t = time.monotonic() - self.rec.started
                self.timer_lbl.configure(text=fmt_time(t))
                try:
                    size = fmt_size(self.rec.path.stat().st_size)
                except OSError:
                    size = "0 B"
                fps = self.rec.stats.get("fps", "–")
                warn = ""
                if self.rec.audio and self.rec.audio.errors:
                    warn = "  ·  ⚠ " + self.rec.audio.errors[0].split(":")[0] + " unavailable"
                self.live_lbl.configure(text=f"{fps} fps  ·  {size}  ·  {HOTKEY_TEXT} to stop{warn}")
                self._update_meters()
                self.root.title(f"● REC {fmt_time(t)} — {APP_NAME}")
        self.root.after(200, self._poll)

    def status(self, text: str, color: str = MUTED):
        self.status_lbl.configure(text=text, fg=color)
        if color != GREEN:
            self.play_btn.pack_forget()
            self.show_btn.pack_forget()

    def _save(self):
        self.settings.update({
            "monitor": self.selected_device,
            "quality": QUALITY_LABELS.index(self.quality_var.get()),
            "codec": self._current_codec(),
            "fps": int(self.fps_var.get()),
            "cursor": bool(self.cursor_var.get()),
            "minimize": bool(self.minimize_var.get()),
            "folder": self.folder_var.get(),
            "sys_audio": bool(self.sys_audio_var.get()),
            "mic": bool(self.mic_var.get()),
        })
        if self.audio_devices.get("render"):
            self.settings["sys_audio_device"] = self._selected_device_id("render", self.sys_dev_var)
        if self.audio_devices.get("capture"):
            self.settings["mic_device"] = self._selected_device_id("capture", self.mic_dev_var)
        save_settings(self.settings)

    def choose_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get(), parent=self.root,
                                    title="Where should recordings be saved?")
        if d:
            self.folder_var.set(str(Path(d)))
            self._save()

    def open_folder(self):
        folder = Path(self.folder_var.get())
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    def play_last(self):
        if self.last_file and self.last_file.exists():
            os.startfile(self.last_file)

    def show_last(self):
        if self.last_file and self.last_file.exists():
            subprocess.Popen(["explorer", "/select,", str(self.last_file)])

    def on_close(self):
        if self.state != "idle" and not self.closing:
            if not messagebox.askyesno(APP_NAME, "A recording is in progress.\nStop and save it, then quit?",
                                       parent=self.root):
                return
            self.closing = True
        if self.state != "idle":
            if self.state == "recording":
                self.stop()
            self.root.after(300, self.on_close)
            return
        self._save()
        self.root.destroy()


def main():
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ScreenRecorder.App")
    except Exception:
        pass
    root = tk.Tk()

    def report(exc, val, tb):
        messagebox.showerror(APP_NAME, "".join(traceback.format_exception(exc, val, tb))[-2000:])

    root.report_callback_exception = report
    _style_window(root)
    App(root)
    root.mainloop()


def _style_window(root: tk.Tk):
    """Dark title bar + a simple red 'record' icon."""
    try:
        root.update_idletasks()
        hwnd = user32.GetParent(root.winfo_id())
        on = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(on), ctypes.sizeof(on))
    except Exception:
        pass
    if Image is None:
        return
    try:
        from PIL import ImageDraw

        size = 256
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((8, 8, size - 8, size - 8), fill=(40, 44, 54, 255))
        d.ellipse((64, 64, size - 64, size - 64), fill=(239, 68, 82, 255))
        root._icon = ImageTk.PhotoImage(img)  # keep a reference
        root.iconphoto(True, root._icon)
    except Exception:
        pass


if __name__ == "__main__":
    main()
