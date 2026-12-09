"""
Audio capture for Screen Recorder (Windows WASAPI, no extra packages besides numpy).

* System sound is recorded with WASAPI loopback ("what you hear") from an output device.
* Microphones are recorded from capture devices.
* Every audio packet comes with the system performance-counter time (QPC) at which it was
  recorded. AudioRecorder places packets on the video's timeline using that time, so audio
  and video stay in sync even when:
    - nothing is playing (Windows delivers no loopback data during silence),
    - the sound card clock drifts slightly against the system clock,
    - a device starts late or glitches.
* All sources are converted to 48 kHz stereo float, mixed, and streamed to FFmpeg through
  a named pipe as raw f32le PCM.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import queue
import threading
import time
import uuid
from collections import deque

import numpy as np

SAMPLE_RATE = 48000
CHANNELS = 2

# ----------------------------------------------------------------- COM bits ---
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.PropVariantClear.argtypes = [ctypes.c_void_p]
_ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                    ctypes.POINTER(ctypes.c_void_p)]
_ole32.CoCreateInstance.restype = ctypes.HRESULT


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, text: str) -> "GUID":
        g = cls()
        ctypes.memmove(ctypes.byref(g), uuid.UUID(text).bytes_le, 16)
        return g


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wt.DWORD)]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", wt.WORD), ("nChannels", wt.WORD), ("nSamplesPerSec", wt.DWORD),
                ("nAvgBytesPerSec", wt.DWORD), ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD),
                ("cbSize", wt.WORD)]


CLSID_MMDeviceEnumerator = GUID.of("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID.of("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioClient = GUID.of("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.of("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
PKEY_Device_FriendlyName = PROPERTYKEY(GUID.of("A45C254E-DF1C-4EFD-8020-67D146A850E0"), 14)

CLSCTX_ALL = 0x17
E_RENDER, E_CAPTURE, E_CONSOLE = 0, 1, 0
DEVICE_STATE_ACTIVE = 1
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR = 0x4
WAVE_FORMAT_PCM, WAVE_FORMAT_IEEE_FLOAT, WAVE_FORMAT_EXTENSIBLE = 1, 3, 0xFFFE


def _call(obj, index: int, *args, argtypes=(), restype=ctypes.HRESULT):
    """Call method #index of a COM interface pointer (HRESULT failures raise OSError)."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _release(obj):
    if obj:
        try:
            _call(obj, 2, restype=ctypes.c_ulong)
        except Exception:
            pass


class _Com:
    def __enter__(self):
        _ole32.CoInitializeEx(None, 0)  # multithreaded apartment for this worker thread
        return self

    def __exit__(self, *exc):
        _ole32.CoUninitialize()


def _enumerator() -> ctypes.c_void_p:
    p = ctypes.c_void_p()
    _ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None, CLSCTX_ALL,
                            ctypes.byref(IID_IMMDeviceEnumerator), ctypes.byref(p))
    return p


def _device_id(dev) -> str:
    p = ctypes.c_void_p()
    _call(dev, 5, ctypes.byref(p), argtypes=(ctypes.POINTER(ctypes.c_void_p),))  # IMMDevice::GetId
    try:
        return ctypes.wstring_at(p.value)
    finally:
        _ole32.CoTaskMemFree(p)


def _device_name(dev) -> str:
    store = ctypes.c_void_p()
    try:
        _call(dev, 4, 0, ctypes.byref(store), argtypes=(wt.DWORD, ctypes.POINTER(ctypes.c_void_p)))
        pv = (ctypes.c_ubyte * 24)()
        _call(store, 5, ctypes.byref(PKEY_Device_FriendlyName), pv,
              argtypes=(ctypes.c_void_p, ctypes.c_void_p))  # IPropertyStore::GetValue
        vt = int.from_bytes(bytes(pv[0:2]), "little")
        name = ""
        if vt == 31:  # VT_LPWSTR
            ptr = ctypes.c_void_p.from_buffer(pv, 8).value
            name = ctypes.wstring_at(ptr) if ptr else ""
        _ole32.PropVariantClear(pv)
        return name
    except OSError:
        return ""
    finally:
        _release(store)


def _list_devices_worker(out: dict):
    with _Com():
        enum = _enumerator()
        try:
            for key, flow in (("render", E_RENDER), ("capture", E_CAPTURE)):
                devices = []
                coll = ctypes.c_void_p()
                _call(enum, 3, flow, DEVICE_STATE_ACTIVE, ctypes.byref(coll),
                      argtypes=(ctypes.c_int, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)))
                count = ctypes.c_uint()
                _call(coll, 3, ctypes.byref(count), argtypes=(ctypes.POINTER(ctypes.c_uint),))
                for i in range(count.value):
                    dev = ctypes.c_void_p()
                    _call(coll, 4, i, ctypes.byref(dev), argtypes=(ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)))
                    devices.append((_device_id(dev), _device_name(dev) or "Unknown device"))
                    _release(dev)
                _release(coll)
                out[key] = devices
                dev = ctypes.c_void_p()
                try:
                    _call(enum, 4, flow, E_CONSOLE, ctypes.byref(dev),
                          argtypes=(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)))
                    out["default_" + key] = _device_id(dev)
                except OSError:
                    out["default_" + key] = None
                _release(dev)
        finally:
            _release(enum)


def list_devices() -> dict:
    """{'render': [(id, name)], 'capture': [...], 'default_render': id, 'default_capture': id}

    Runs on its own thread so COM is never initialised on the Tk thread.
    """
    out: dict = {"render": [], "capture": [], "default_render": None, "default_capture": None}
    err: list = []

    def run():
        try:
            _list_devices_worker(out)
        except Exception as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(10)
    return out


# ------------------------------------------------------------ capture source ---
class AudioSource(threading.Thread):
    """Captures one WASAPI endpoint and pushes (qpc_ns | None, float32[n, 2]) packets."""

    def __init__(self, label: str, device_id: str | None, loopback: bool):
        super().__init__(daemon=True, name=f"audio-{label}")
        self.label, self.device_id, self.loopback = label, device_id, loopback
        self.packets: queue.Queue = queue.Queue()
        self.error: str | None = None
        self.ready = threading.Event()
        self._halt = threading.Event()
        self.peak = 0.0

    def stop(self):
        self._halt.set()

    def run(self):
        try:
            with _Com():
                self._capture()
        except Exception as e:  # noqa: BLE001
            self.error = f"{self.label}: {e}"
        finally:
            self.ready.set()

    def _open_device(self, enum):
        dev = ctypes.c_void_p()
        if self.device_id:
            try:
                _call(enum, 5, self.device_id, ctypes.byref(dev),
                      argtypes=(wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)))
                return dev
            except OSError:
                pass  # device gone -> fall back to the default one
        _call(enum, 4, E_RENDER if self.loopback else E_CAPTURE, E_CONSOLE, ctypes.byref(dev),
              argtypes=(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)))
        return dev

    def _capture(self):
        enum = _enumerator()
        dev = client = cap = ctypes.c_void_p()
        try:
            dev = self._open_device(enum)
            client = ctypes.c_void_p()
            _call(dev, 3, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(client),
                  argtypes=(ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)))
            base_flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self.loopback else 0
            init_args = (ctypes.c_int, wt.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p,
                         ctypes.c_void_p)

            # Preferred: ask Windows to convert to 48 kHz stereo float for us.
            want = WAVEFORMATEX(WAVE_FORMAT_IEEE_FLOAT, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * 8, 8, 32, 0)
            fmt = ("float", CHANNELS, SAMPLE_RATE, 32)
            try:
                _call(client, 3, 0, base_flags | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM |
                      AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY, 2_000_000, 0, ctypes.byref(want), None,
                      argtypes=init_args)
            except OSError:
                # Fallback: device mix format, converted here.
                _release(client)
                client = ctypes.c_void_p()
                _call(dev, 3, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(client),
                      argtypes=(ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)))
                pwfx = ctypes.c_void_p()
                _call(client, 8, ctypes.byref(pwfx), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
                mix = WAVEFORMATEX.from_address(pwfx.value)
                tag = mix.wFormatTag
                if tag == WAVE_FORMAT_EXTENSIBLE:
                    tag = ctypes.c_uint32.from_address(pwfx.value + 24).value  # SubFormat.Data1
                fmt = ("float" if tag == WAVE_FORMAT_IEEE_FLOAT else "pcm", mix.nChannels,
                       mix.nSamplesPerSec, mix.wBitsPerSample)
                try:
                    _call(client, 3, 0, base_flags, 2_000_000, 0, pwfx, None, argtypes=init_args)
                finally:
                    _ole32.CoTaskMemFree(pwfx)

            # Loopback packets are stamped when Windows hands them to the output device, which
            # is ~2 device periods before they are actually heard. Players line video up with
            # what is heard, so shift loopback stamps by that amount (measured ~20 ms here).
            offset_ns = 0
            if self.loopback:
                period, min_period = ctypes.c_longlong(), ctypes.c_longlong()
                try:
                    _call(client, 9, ctypes.byref(period), ctypes.byref(min_period),
                          argtypes=(ctypes.POINTER(ctypes.c_longlong), ctypes.POINTER(ctypes.c_longlong)))
                    offset_ns = 2 * period.value * 100
                except OSError:
                    offset_ns = 20_000_000

            cap = ctypes.c_void_p()
            _call(client, 14, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap),
                  argtypes=(ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)))
            _call(client, 10)  # Start
            self.ready.set()

            kind, ch, rate, bits = fmt
            n_next = ctypes.c_uint32()
            data_p = ctypes.c_void_p()
            frames = ctypes.c_uint32()
            flags = wt.DWORD()
            dev_pos = ctypes.c_uint64()
            qpc = ctypes.c_uint64()
            gb_args = (ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(wt.DWORD),
                       ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
            while not self._halt.is_set():
                time.sleep(0.005)
                while True:
                    _call(cap, 5, ctypes.byref(n_next), argtypes=(ctypes.POINTER(ctypes.c_uint32),))
                    if n_next.value == 0:
                        break
                    _call(cap, 3, ctypes.byref(data_p), ctypes.byref(frames), ctypes.byref(flags),
                          ctypes.byref(dev_pos), ctypes.byref(qpc), argtypes=gb_args)
                    n = frames.value
                    if flags.value & AUDCLNT_BUFFERFLAGS_SILENT or not data_p.value:
                        samples = np.zeros((n, ch), np.float32)
                    else:
                        samples = _to_float(data_p.value, n, ch, kind, bits)
                    _call(cap, 4, n, argtypes=(ctypes.c_uint32,))  # ReleaseBuffer
                    stamp = (None if flags.value & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR
                             else qpc.value * 100 + offset_ns)
                    out = _to_stereo_48k(samples, ch, rate)
                    if len(out):
                        self.peak = max(self.peak, float(np.abs(out).max()))
                        self.packets.put((stamp, out))
            _call(client, 11)  # Stop
        finally:
            _release(cap)
            _release(client)
            _release(dev)
            _release(enum)


def _to_float(addr: int, n: int, ch: int, kind: str, bits: int) -> np.ndarray:
    count = n * ch
    if kind == "float" and bits == 32:
        arr = np.ctypeslib.as_array((ctypes.c_float * count).from_address(addr)).copy()
    elif bits == 16:
        arr = np.ctypeslib.as_array((ctypes.c_int16 * count).from_address(addr)).astype(np.float32) / 32768
    elif bits == 32:
        arr = np.ctypeslib.as_array((ctypes.c_int32 * count).from_address(addr)).astype(np.float32) / 2 ** 31
    elif bits == 24:
        raw = np.frombuffer(ctypes.string_at(addr, count * 3), np.uint8).reshape(-1, 3).astype(np.int32)
        val = raw[:, 0] | (raw[:, 1] << 8) | (raw[:, 2] << 16)
        val = np.where(val & 0x800000, val - 0x1000000, val)
        arr = val.astype(np.float32) / 2 ** 23
    else:
        raise RuntimeError(f"unsupported audio format ({bits}-bit)")
    return arr.reshape(n, ch)


def _to_stereo_48k(samples: np.ndarray, ch: int, rate: int) -> np.ndarray:
    if ch == 1:
        samples = np.repeat(samples, 2, axis=1)
    elif ch > 2:
        samples = samples[:, :2]
    if rate != SAMPLE_RATE and len(samples):
        n_out = int(round(len(samples) * SAMPLE_RATE / rate))
        x_old = np.arange(len(samples))
        x_new = np.linspace(0, len(samples) - 1, n_out)
        samples = np.stack([np.interp(x_new, x_old, samples[:, c]) for c in range(2)], axis=1)
    return np.ascontiguousarray(samples, dtype=np.float32)


# ------------------------------------------------------------------- mixer ---
class _Track:
    TOLERANCE = SAMPLE_RATE // 100  # 10 ms of timing jitter is ignored

    def __init__(self, source: AudioSource):
        self.source = source
        self.chunks: deque[np.ndarray] = deque()
        self.pos = 0  # samples placed on the timeline (relative to video frame 0)

    def place(self, stamp_ns: int | None, data: np.ndarray, t0_ns: int):
        idx = self.pos if stamp_ns is None else round((stamp_ns - t0_ns) * SAMPLE_RATE / 1e9)
        diff = idx - self.pos
        if diff > self.TOLERANCE:  # gap (silence / device hiccup / drift) -> fill with silence
            self.chunks.append(np.zeros((diff, CHANNELS), np.float32))
            self.pos = idx
        elif diff < -self.TOLERANCE:  # overlaps what is already placed (late / before frame 0)
            data = data[-diff:]
        if len(data):
            self.chunks.append(data)
            self.pos += len(data)

    def pad_to(self, n: int):
        if self.pos < n:
            self.chunks.append(np.zeros((n - self.pos, CHANNELS), np.float32))
            self.pos = n

    def take(self, n: int) -> np.ndarray:
        parts, need = [], n
        while need > 0 and self.chunks:
            c = self.chunks.popleft()
            if len(c) > need:
                self.chunks.appendleft(c[need:])
                c = c[:need]
            parts.append(c)
            need -= len(c)
        return np.concatenate(parts) if parts else np.zeros((0, CHANNELS), np.float32)


class AudioRecorder:
    """Records + mixes audio sources and streams them to FFmpeg through a named pipe.

    Call observe_frame() for every captured video frame (wall-clock receive time + frame
    pts) so the recorder can work out when video frame 0 was captured.
    """

    LATENCY_NS = 250_000_000  # how far behind real time the mixer runs (lets late packets arrive)
    # The first few frames after FFmpeg starts are logged 40-100 ms late, later ones ~3 ms late.
    T0_SETTLE_NS = 3_000_000_000
    T0_SETTLE_FRAMES = 8
    T0_REFINE_NS = 5_000_000  # after settling, adopt a better estimate if it is >5 ms earlier

    def __init__(self, sources: list[tuple[str, str | None, bool]]):
        self.sources = [AudioSource(label, dev, loop) for label, dev, loop in sources]
        self.pipe_name = rf"\\.\pipe\screen-recorder-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._pipe = None
        self._t0_est: int | None = None
        self._t0_first_seen = 0
        self._t0_frames = 0
        self.t0_ns: int | None = None
        self._end_ns: int | None = None
        self._finish = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name="audio-mixer")
        self.errors: list[str] = []
        self.samples_written = 0
        self._connected = False
        self.last_pts = 0.0  # timestamp of the newest captured video frame (s)

    # ---- lifecycle
    def start(self):
        _k32.CreateNamedPipeW.restype = wt.HANDLE
        _k32.CreateNamedPipeW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD,
                                          wt.DWORD, ctypes.c_void_p]
        h = _k32.CreateNamedPipeW(self.pipe_name, 0x2, 0, 1, 1 << 20, 1 << 20, 0, None)
        if not h or h == wt.HANDLE(-1).value:
            raise OSError(ctypes.get_last_error(), "Could not create the audio pipe")
        self._pipe = h
        for s in self.sources:
            s.start()
        for s in self.sources:
            s.ready.wait(3)
            if s.error:
                self.errors.append(s.error)
        self._thread.start()

    def observe_frame(self, recv_ns: int, pts_seconds: float):
        self.last_pts = max(self.last_pts, pts_seconds)
        est = recv_ns - int(pts_seconds * 1e9)
        if self.t0_ns is not None:
            # Refine: a frame that reached us faster proves frame 0 was captured earlier.
            # Shifting t0 earlier just delays upcoming audio by a few ms (tiny one-off gap).
            if est < self.t0_ns - self.T0_REFINE_NS:
                self.t0_ns = est
            return
        with self._lock:
            if self._t0_est is None:
                self._t0_first_seen = recv_ns
            self._t0_est = est if self._t0_est is None else min(self._t0_est, est)
            self._t0_frames += 1

    def video_end_ns(self, fps: int = 60) -> int | None:
        """perf_counter_ns time at which the last captured video frame ends."""
        t0 = self.t0_ns if self.t0_ns is not None else self._t0_est
        if t0 is None:
            return None
        return t0 + int((self.last_pts + 1 / fps) * 1e9)

    def set_end(self, end_ns: int):
        """Recording stops at end_ns (perf_counter_ns clock): no audio after this is written."""
        if self._end_ns is None:
            self._end_ns = end_ns

    def finish(self, end_ns: int | None = None, timeout: float = 10):
        """Stop at end_ns (perf_counter_ns clock; default now) and close the pipe."""
        if self._end_ns is None:
            self._end_ns = end_ns or time.perf_counter_ns()
        self._finish.set()
        if not self._connected:  # FFmpeg never opened the pipe -> unblock ConnectNamedPipe now
            self._poke_pipe()
        self._thread.join(timeout)
        for s in self.sources:
            s.stop()
        if self._thread.is_alive():  # still waiting for FFmpeg to open the pipe -> unblock it
            self._poke_pipe()
            self._thread.join(2)

    def levels(self) -> dict[str, float]:
        out = {}
        for s in self.sources:
            out[s.label], s.peak = s.peak, 0.0
        return out

    # ---- internals
    def _poke_pipe(self):
        _k32.CreateFileW.restype = wt.HANDLE
        _k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                     wt.HANDLE]
        h = _k32.CreateFileW(self.pipe_name, 0x80000000, 0, None, 3, 0, None)
        if h and h != wt.HANDLE(-1).value:
            _k32.CloseHandle(wt.HANDLE(h))

    def _write(self, data: np.ndarray) -> bool:
        buf = data.astype(np.float32, copy=False).tobytes()
        view = memoryview(buf)
        written = wt.DWORD()
        while len(view):
            chunk = view[: 1 << 20]
            cbuf = (ctypes.c_char * len(chunk)).from_buffer_copy(chunk)
            if not _k32.WriteFile(wt.HANDLE(self._pipe), cbuf, len(chunk), ctypes.byref(written), None):
                return False
            view = view[written.value:]
        self.samples_written += len(data)
        return True

    def _settle_t0(self) -> bool:
        if self.t0_ns is not None:
            return True
        with self._lock:
            if self._t0_est is None:
                return False
            now = time.perf_counter_ns()
            if (self._t0_frames >= self.T0_SETTLE_FRAMES or now - self._t0_first_seen >= self.T0_SETTLE_NS
                    or self._finish.is_set()):
                self.t0_ns = self._t0_est
        return self.t0_ns is not None

    def _run(self):
        _k32.ConnectNamedPipe.argtypes = [wt.HANDLE, ctypes.c_void_p]
        ok = _k32.ConnectNamedPipe(wt.HANDLE(self._pipe), None) or ctypes.get_last_error() == 535
        self._connected = True
        tracks = [_Track(s) for s in self.sources]
        emitted = 0
        pipe_ok = bool(ok) and not self._finish.is_set()
        try:
            while True:
                finishing = self._finish.is_set()
                if self._settle_t0():
                    t0 = self.t0_ns
                    for tr in tracks:
                        while True:
                            try:
                                stamp, data = tr.source.packets.get_nowait()
                            except queue.Empty:
                                break
                            tr.place(stamp, data, t0)
                    now = time.perf_counter_ns()
                    if finishing and now >= self._end_ns + self.LATENCY_NS:
                        target = max(0, round((self._end_ns - t0) * SAMPLE_RATE / 1e9))
                    else:
                        target = max(0, round((min(now, self._end_ns or now) - self.LATENCY_NS - t0)
                                              * SAMPLE_RATE / 1e9))
                    if target > emitted:
                        n = target - emitted
                        mix = np.zeros((n, CHANNELS), np.float32)
                        for tr in tracks:
                            tr.pad_to(target)
                            mix += tr.take(n)
                        np.clip(mix, -1.0, 1.0, out=mix)
                        if pipe_ok:
                            pipe_ok = self._write(mix)
                        emitted = target
                    if finishing and now >= self._end_ns + self.LATENCY_NS:
                        break
                elif finishing:
                    break  # never saw a video frame
                time.sleep(0.02)
        finally:
            for s in self.sources:
                s.stop()
            _k32.FlushFileBuffers(wt.HANDLE(self._pipe))
            _k32.DisconnectNamedPipe(wt.HANDLE(self._pipe))
            _k32.CloseHandle(wt.HANDLE(self._pipe))
