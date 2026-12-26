"""Capture the sound of a single Windows application (WASAPI process loopback).

Windows 10 20348+/11 only. Implemented with plain ctypes so the frozen app
needs no extra packages.

    cap = ProcessLoopback(pid, on_block=lambda pcm: ...)
    cap.start(); ...; cap.stop()
"""
import ctypes
import ctypes.wintypes as wt
import re
import threading
import time

import numpy as np

ole32 = ctypes.OleDLL("ole32")
mmdevapi = ctypes.WinDLL("Mmdevapi")
kernel32 = ctypes.WinDLL("kernel32")
user32 = ctypes.WinDLL("user32")

HRESULT = ctypes.c_long
E_PENDING = -2147483634  # 0x8000000E
ULONG = ctypes.c_ulong
REFERENCE_TIME = ctypes.c_longlong
LPCWSTR = ctypes.c_wchar_p

CLSCTX_ALL = 23
COINIT_MULTITHREADED = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0
VT_BLOB = 65

IID_IAudioClient = "{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}"
IID_IAudioCaptureClient = "{C8ADBD64-E71E-48a0-A4DE-185C395CD317}"
IID_UNKNOWN_BYTES = bytes.fromhex("0000000000000000c000000000000046")
IID_HANDLER_BYTES = bytes.fromhex("ab49d94162984a4480f6c261334da5eb")
IID_AGILE_BYTES = bytes.fromhex("942bea94cce9e049c0ffee64ca8f5b90")

user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD,
                                                ctypes.c_wchar_p, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, ctypes.c_wchar_p]
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_string(cls, text):
        text = text.strip("{}")
        a, b, c, d, e = text.split("-")
        g = cls()
        g.Data1 = int(a, 16)
        g.Data2 = int(b, 16)
        g.Data3 = int(c, 16)
        g.Data4 = (ctypes.c_ubyte * 8)(*bytes.fromhex(d + e))
        return g


class PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [("TargetProcessId", wt.DWORD), ("ProcessLoopbackMode", ctypes.c_int)]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int),
                ("ProcessLoopbackParams", PROCESS_LOOPBACK_PARAMS)]


class BLOB(ctypes.Structure):
    _fields_ = [("cbSize", wt.ULONG), ("pBlobData", ctypes.POINTER(ctypes.c_byte))]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
                ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("blob", BLOB), ("pad", ctypes.c_byte * 8)]


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort),
                ("nSamplesPerSec", ctypes.c_ulong), ("nAvgBytesPerSec", ctypes.c_ulong),
                ("nBlockAlign", ctypes.c_ushort), ("wBitsPerSample", ctypes.c_ushort),
                ("cbSize", ctypes.c_ushort)]


HandlerProc = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p)
QueryProc = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
RefProc = ctypes.WINFUNCTYPE(ULONG, ctypes.c_void_p)


class IActivateAudioInterfaceCompletionHandler(ctypes.Structure):
    _fields_ = [("QueryInterface", QueryProc), ("AddRef", RefProc),
                ("Release", RefProc), ("ActivateCompleted", HandlerProc)]


class ProcessLoopback:
    """Delivers 16 kHz mono int16 blocks of 100 ms through on_block()."""

    def __init__(self, pid, on_block=None, on_error=None):
        self.pid = pid
        self.on_block = on_block or (lambda x: None)
        self.on_error = on_error or (lambda e: None)
        self._stop = threading.Event()
        self._thread = None
        self._client = None
        self._capture = None
        self._event = None
        self._fmt = None

    # -- public ---------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(2)

    # -- internals ------------------------------------------------------
    def _run(self):
        try:
            ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        except OSError:
            pass
        try:
            self._open()
            self._loop()
        except Exception as exc:  # noqa: BLE001
            self.on_error(exc)
        finally:
            self._close()
            ole32.CoUninitialize()

    def _open(self):
        params = AUDIOCLIENT_ACTIVATION_PARAMS()
        params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        params.ProcessLoopbackParams.TargetProcessId = self.pid
        params.ProcessLoopbackParams.ProcessLoopbackMode = \
            PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE

        prop = PROPVARIANT()
        prop.vt = VT_BLOB
        prop.blob.cbSize = ctypes.sizeof(params)
        prop.blob.pBlobData = ctypes.cast(ctypes.pointer(params),
                                          ctypes.POINTER(ctypes.c_byte))

        done = threading.Event()
        result = {"hr": None, "ptr": None}

        def query(this, riid, out):
            iid = ctypes.string_at(riid, 16)
            if iid in (IID_UNKNOWN_BYTES, IID_HANDLER_BYTES, IID_AGILE_BYTES):
                ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = this
                return 0
            return 0x80004002  # E_NOINTERFACE

        def addref(this):
            return 2

        def release(this):
            return 1

        def completed(this, operation):
            if operation:
                vtable = ctypes.cast(operation, ctypes.POINTER(ctypes.c_void_p))[0]
                fn = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_void_p)(ctypes.cast(
                                            vtable, ctypes.POINTER(ctypes.c_void_p))[3])
                hr = HRESULT(0)
                ptr = ctypes.c_void_p()
                fn(operation, ctypes.byref(hr), ctypes.byref(ptr))
                result["hr"] = hr.value
                result["ptr"] = ptr.value
            done.set()
            return 0

        # COM object: the interface pointer must point to a struct whose first
        # field is the vtable pointer, so keep the vtable separately.
        self._cbs = (QueryProc(query), RefProc(addref), RefProc(release),
                     HandlerProc(completed))
        vtable = (ctypes.c_void_p * 4)(*[ctypes.cast(cb, ctypes.c_void_p)
                                         for cb in self._cbs])
        self._vtable = vtable

        class _HandlerObj(ctypes.Structure):
            _fields_ = [("vt", ctypes.POINTER(ctypes.c_void_p))]

        handler = _HandlerObj(ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p)))
        self._handler = handler

        mmdevapi.ActivateAudioInterfaceAsync.argtypes = [
            LPCWSTR, ctypes.POINTER(GUID), ctypes.POINTER(PROPVARIANT),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        mmdevapi.ActivateAudioInterfaceAsync.restype = HRESULT

        iid = GUID.from_string(IID_IAudioClient)
        op = ctypes.c_void_p()
        hr = mmdevapi.ActivateAudioInterfaceAsync(
            "VAD\\Process_Loopback", ctypes.byref(iid), ctypes.byref(prop),
            ctypes.cast(ctypes.byref(handler), ctypes.c_void_p), ctypes.byref(op))
        if hr < 0 and hr != E_PENDING:
            raise OSError(f"ActivateAudioInterfaceAsync: 0x{hr & 0xffffffff:08x}")
        if not done.wait(5):
            raise TimeoutError("Аудиодвижок не ответил на запрос захвата программы.")
        if result["hr"] is not None and result["hr"] < 0:
            raise OSError(f"Захват программы: 0x{result['hr'] & 0xffffffff:08x}")
        if not result["ptr"]:
            raise OSError("Захват программы не вернул аудиоинтерфейс.")

        self._client = result["ptr"]
        self._vt = ctypes.cast(self._client, ctypes.POINTER(ctypes.c_void_p))[0]

        def method(index, *argtypes):
            proto = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)
            fn = ctypes.cast(self._vt, ctypes.POINTER(ctypes.c_void_p))[index]
            return proto(fn)

        # GetMixFormat; process loopback does not implement it, and then the
        # only accepted format is 48 kHz / 2 ch / float32.
        fmt_ptr = ctypes.c_void_p()
        hr = method(8, ctypes.POINTER(ctypes.c_void_p))(self._client, ctypes.byref(fmt_ptr))
        if hr >= 0 and fmt_ptr:
            fmt = ctypes.cast(fmt_ptr, ctypes.POINTER(WAVEFORMATEX)).contents
            self._float = self._is_float(fmt, fmt_ptr)
            self._fmt = fmt
        else:
            self._fmt = WAVEFORMATEX(wFormatTag=WAVE_FORMAT_IEEE_FLOAT, nChannels=2,
                                     nSamplesPerSec=48000, nAvgBytesPerSec=48000 * 8,
                                     nBlockAlign=8, wBitsPerSample=32, cbSize=0)
            self._float = True
            fmt_ptr = ctypes.cast(ctypes.pointer(self._fmt), ctypes.c_void_p)
        fmt = self._fmt

        self._event = kernel32.CreateEventW(None, False, False, None)
        hr = method(3, ctypes.c_int, wt.DWORD, REFERENCE_TIME, REFERENCE_TIME,
                    ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p)(
            self._client, AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            2_000_000, 0, ctypes.cast(fmt_ptr, ctypes.POINTER(WAVEFORMATEX)), None)
        if hr < 0:
            raise OSError(f"Initialize: 0x{hr & 0xffffffff:08x}")
        hr = method(13, wt.HANDLE)(self._client, self._event)
        if hr < 0:
            raise OSError(f"SetEventHandle: 0x{hr & 0xffffffff:08x}")

        # GetService(IAudioCaptureClient)
        iid_cap = GUID.from_string(IID_IAudioCaptureClient)
        cap = ctypes.c_void_p()
        hr = method(14, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
            self._client, ctypes.byref(iid_cap), ctypes.byref(cap))
        if hr < 0 or not cap:
            raise OSError(f"GetService: 0x{hr & 0xffffffff:08x}")
        self._capture = cap
        self._cap_vt = ctypes.cast(cap, ctypes.POINTER(ctypes.c_void_p))[0]
        self._start = method(10)
        self._stop_client = method(11)
        self._start(self._client)

    @staticmethod
    def _is_float(fmt, ptr):
        if fmt.wFormatTag == WAVE_FORMAT_IEEE_FLOAT:
            return True
        if fmt.wFormatTag == WAVE_FORMAT_EXTENSIBLE:
            raw = ctypes.string_at(ptr, 40)
            sub = raw[24:40]
            return sub[:4] == b"\x03\x00\x00\x00" and sub[4:6] == b"\x00\x00"
        return False

    def _loop(self):
        pending = np.zeros(0, dtype=np.float32)
        src_rate = self._fmt.nSamplesPerSec
        channels = self._fmt.nChannels
        block_in = int(round(src_rate * 0.1))
        need = 1600  # 100 ms at 16 kHz

        while not self._stop.is_set():
            kernel32.WaitForSingleObject(self._event, 100)
            data = self._drain()
            if data is not None and len(data):
                pending = np.concatenate([pending, data])
            while len(pending) >= block_in:
                chunk = pending[:block_in]
                pending = pending[block_in:]
                out = self._resample(chunk, src_rate, need)
                self.on_block((np.clip(out, -1, 1) * 32767).astype("<i2"))

    def _drain(self):
        cap = self._capture
        vt = self._cap_vt

        def m(index, *argtypes):
            proto = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)
            fn = ctypes.cast(vt, ctypes.POINTER(ctypes.c_void_p))[index]
            return proto(fn)

        get_buffer = m(3, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT),
                       ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_ulonglong),
                       ctypes.POINTER(ctypes.c_ulonglong))
        release = m(4, wt.UINT)
        next_packet = m(5, ctypes.POINTER(wt.UINT))
        chunks = []
        while True:
            size = wt.UINT(0)
            hr = next_packet(cap, ctypes.byref(size))
            if hr < 0 or size.value == 0:
                break
            data = ctypes.c_void_p()
            frames = wt.UINT(0)
            flags = wt.DWORD(0)
            hr = get_buffer(cap, ctypes.byref(data), ctypes.byref(frames),
                            ctypes.byref(flags), None, None)
            if hr < 0:
                break
            n = frames.value
            channels = self._fmt.nChannels
            if flags.value & AUDCLNT_BUFFERFLAGS_SILENT or not data:
                arr = np.zeros((n, channels), dtype=np.float32)
            else:
                dtype = np.float32 if self._float else np.int16
                raw = ctypes.string_at(data, n * channels * np.dtype(dtype).itemsize)
                arr = np.frombuffer(raw, dtype=dtype).reshape(n, channels).astype(np.float32)
                if not self._float:
                    arr /= 32768.0
            release(cap, n)
            chunks.append(arr.mean(axis=1))
        return np.concatenate(chunks) if chunks else None

    @staticmethod
    def _resample(mono, src_rate, need):
        if src_rate == 16000:
            return mono[:need] if len(mono) >= need else np.pad(mono, (0, need - len(mono)))
        if len(mono) == need:
            return mono
        idx = np.linspace(0, len(mono) - 1, need)
        return np.interp(idx, np.arange(len(mono)), mono).astype(np.float32)

    def _close(self):
        try:
            if self._client:
                self._stop_client(self._client)
        except Exception:
            pass
        try:
            if self._client:
                vtable = ctypes.cast(self._client, ctypes.POINTER(ctypes.c_void_p))[0]
                release = ctypes.WINFUNCTYPE(ULONG, ctypes.c_void_p)(
                    ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[2])
                release(self._client)
        except Exception:
            pass
        if self._event:
            kernel32.CloseHandle(self._event)
        self._client = self._capture = self._event = None


# ---------------------------------------------------------------------------
# Application list for the GUI
# ---------------------------------------------------------------------------
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

SKIP_EXE = {"explorer.exe", "textinputhost.exe", "applicationframehost.exe",
            "searchapp.exe", "searchhost.exe", "shellexperiencehost.exe",
            "startmenuexperiencehost.exe", "lockapp.exe", "widgetservice.exe",
            "peopleapp.exe", "systemsettings.exe", "video_subs.exe",
            "livesubtitles.exe", "python.exe", "pythonw.exe"}
SKIP_TITLE = {"program manager", "windows input experience",
              "интерфейс ввода windows", "default ime", "msctfime ui",
              "поиск", "search", "task switching"}


def _exe_name(pid):
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def list_apps():
    """Visible top-level windows: [(exe_path, pid, title)], one per program."""
    result = {}
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [EnumProc, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL

    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if not length:
            return True
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        path = _exe_name(pid.value)
        if not path or "\\Windows\\" in path.lower():
            return True
        name = path.rsplit("\\", 1)[-1]
        if name.lower() in SKIP_EXE:
            return True
        if title.value.strip().lower() in SKIP_TITLE:
            return True
        if re.match(r"^[a-z]:\\", title.value.strip(), re.I):
            return True
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        if rect.right - rect.left < 80 or rect.bottom - rect.top < 40:
            return True
        result.setdefault(name.lower(), (path, pid.value, title.value))
        return True

    user32.EnumWindows(EnumProc(visit), 0)
    return sorted(result.values(), key=lambda x: x[2].lower())
