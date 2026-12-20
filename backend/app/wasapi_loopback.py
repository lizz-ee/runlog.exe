"""
WASAPI per-process loopback capture (Windows build 20348+).

Captures the audio of ONE process tree (Marathon) instead of the whole system
default-speaker loopback — so Discord, music, and notifications never leak into
clips. Uses ActivateAudioInterfaceAsync with AUDIOCLIENT_ACTIVATION_TYPE_PROCESS
_LOOPBACK via ctypes (no third-party dependency).

`record_process_loopback` performs ALL COM/client init up front and only opens
the WAV once capture has actually started, so a caller can catch any exception
and fall back to whole-system loopback with no half-written file. It is the
caller's job to provide a stop Event and to have found the target PID.

This is the only place in the backend that hand-rolls a COM completion handler
vtable; keep the ctypes plumbing here and out of audio_sidecar.py.
"""

from __future__ import annotations

import ctypes
import time
import threading
import wave
from ctypes import wintypes

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
_VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
_AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
_PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0

_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
_AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
_AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000

_WAVE_FORMAT_PCM = 1
_VT_BLOB = 0x41
_REFTIMES_PER_SEC = 10_000_000  # 100-ns units
_S_OK = 0
_COINIT_MULTITHREADED = 0x0
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_AUDCLNT_S_BUFFER_EMPTY = 0x08890001
_INFINITE = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258

# vtable slot indexes (IUnknown occupies 0,1,2 on every interface)
_IAUDIOCLIENT_INITIALIZE = 3
_IAUDIOCLIENT_START = 10
_IAUDIOCLIENT_STOP = 11
_IAUDIOCLIENT_SETEVENTHANDLE = 13
_IAUDIOCLIENT_GETSERVICE = 14
_IASYNCOP_GETACTIVATERESULT = 3
_ICAPTURE_GETBUFFER = 3
_ICAPTURE_RELEASEBUFFER = 4
_IUNKNOWN_RELEASE = 2


def _guid(s: str) -> "GUID":
    g = GUID()
    if ctypes.windll.ole32.IIDFromString(ctypes.c_wchar_p("{" + s + "}"), ctypes.byref(g)) != _S_OK:
        raise OSError(f"bad GUID {s}")
    return g


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1  # C WAVEFORMATEX is 18 bytes — no tail padding after cbSize
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


class _PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", ctypes.c_int)]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("ProcessLoopbackParams", _PROCESS_LOOPBACK_PARAMS)]


class PROPVARIANT_BLOB(ctypes.Structure):
    # PROPVARIANT laid out for the VT_BLOB case on 64-bit (vt + 3 reserved WORDs,
    # then a BLOB{ULONG cbSize; void* pBlobData} that is 8-byte aligned).
    _fields_ = [("vt", wintypes.WORD), ("r1", wintypes.WORD), ("r2", wintypes.WORD),
                ("r3", wintypes.WORD), ("cbSize", wintypes.DWORD), ("pad", wintypes.DWORD),
                ("pBlobData", ctypes.c_void_p)]


# IIDs
_IID_IAudioClient = "1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"
_IID_IAudioCaptureClient = "C8ADBD64-E71E-48a0-A4DE-185C395CD317"
_IID_ICompletionHandler = "41D949AB-9862-444A-80F6-C261334DA5EB"
_IID_IAsyncOperation = "72A22D78-CDE4-431D-B8CC-843A71199B6D"
_IID_IUnknown = "00000000-0000-0000-C000-000000000046"


def _bind_method(ptr, index, restype, argtypes):
    """Bind a method for exactly the lifetime of its owning COM interface."""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _vcall(ptr, index, restype, argtypes, *args):
    return _bind_method(ptr, index, restype, argtypes)(ptr, *args)


_handler_lock = threading.RLock()
_handler_states = {}
_handler_callbacks = None
_handler_vtable = None
_IID_IAgileObject = "94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90"


def _handler_addref(this):
    with _handler_lock:
        state = _handler_states.get(this)
        if state is None:
            return 0
        state["references"] += 1
        return state["references"]


def _handler_release(this):
    with _handler_lock:
        state = _handler_states.get(this)
        if state is None:
            return 0
        state["references"] -= 1
        remaining = state["references"]
        if remaining == 0:
            del _handler_states[this]
    if remaining == 0:
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(state["handle"]))
    return remaining


def _handler_query(this, riid, output):
    supported = {_IID_ICompletionHandler.lower(), _IID_IUnknown.lower(), _IID_IAgileObject.lower()}
    requested = bytes(ctypes.cast(riid, ctypes.POINTER(GUID))[0])
    if any(requested == bytes(_guid(iid)) for iid in supported):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = this
        _handler_addref(this)
        return _S_OK
    ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = None
    return -2147467262


def _handler_activated(this, operation):
    with _handler_lock:
        state = _handler_states.get(this)
    if state is None:
        return -2147467261
    ctypes.windll.kernel32.SetEvent(wintypes.HANDLE(state["handle"]))
    state["completed"].set()
    return _S_OK


def _build_completion_handler(done_event_handle):
    """Keep callback code and object memory alive for the complete COM lifetime."""
    global _handler_callbacks, _handler_vtable
    with _handler_lock:
        if _handler_vtable is None:
            query = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            reference = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
            activated = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
            _handler_callbacks = (query(_handler_query), reference(_handler_addref),
                                  reference(_handler_release), activated(_handler_activated))
            _handler_vtable = (ctypes.c_void_p * 4)(
                *(ctypes.cast(callback, ctypes.c_void_p) for callback in _handler_callbacks)
            )
        instance = (ctypes.c_void_p * 1)(ctypes.addressof(_handler_vtable))
        pointer = ctypes.cast(instance, ctypes.c_void_p)
        state = {"object": instance, "references": 1, "handle": done_event_handle,
                 "completed": threading.Event()}
        _handler_states[pointer.value] = state
        return pointer, state


def _configure_activation_apis():
    kernel32, ole32, mmdevapi = ctypes.windll.kernel32, ctypes.windll.ole32, ctypes.windll.mmdevapi
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.IIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(GUID)]
    ole32.IIDFromString.restype = ctypes.c_long
    mmdevapi.ActivateAudioInterfaceAsync.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(GUID), ctypes.POINTER(PROPVARIANT_BLOB),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    mmdevapi.ActivateAudioInterfaceAsync.restype = ctypes.c_long
    return kernel32, ole32, mmdevapi


def _write_silence(wav, frames, frame_bytes):
    while frames > 0:
        chunk = min(frames, 48000)
        wav.writeframesraw(b"\0" * (chunk * frame_bytes))
        frames -= chunk


class _EventSetupUnavailable(OSError):
    """Retry activation in timer mode before any audio has been written."""


def record_process_loopback(pid, wav_path, stop, sample_rate=48000, channels=2, on_packet=None):
    """Capture process audio and report packet timestamps in QPC seconds.

    Callback and event ownership survives cancellation while Windows completes
    asynchronous activation. Packet gaps are represented by PCM silence.
    """
    try:
        _record_process(pid, wav_path, stop, sample_rate, channels, on_packet, event_driven=True)
    except _EventSetupUnavailable:
        if not stop.is_set():
            _record_process(pid, wav_path, stop, sample_rate, channels, on_packet, event_driven=False)


def _record_process(pid, wav_path, stop, sample_rate, channels, on_packet, *, event_driven):
    kernel32, ole32, mmdevapi = _configure_activation_apis()
    initialized = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    if initialized < 0:
        raise OSError(f"COM initialization failed hr={initialized & 0xFFFFFFFF:#x}")
    audio_client, capture_client, async_op = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    handler = None
    done = None
    ready = None
    started = False
    try:
        if stop.is_set():
            return
        fmt = WAVEFORMATEX(_WAVE_FORMAT_PCM, channels, sample_rate,
                           sample_rate * channels * 2, channels * 2, 16, 0)
        params = AUDIOCLIENT_ACTIVATION_PARAMS(
            _AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            _PROCESS_LOOPBACK_PARAMS(int(pid), _PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE),
        )
        prop = PROPVARIANT_BLOB()
        prop.vt, prop.cbSize = _VT_BLOB, ctypes.sizeof(params)
        prop.pBlobData = ctypes.cast(ctypes.byref(params), ctypes.c_void_p)
        done = kernel32.CreateEventW(None, True, False, None)
        if not done:
            raise OSError("Could not create audio activation event")
        handler, state = _build_completion_handler(done)
        iid_client = _guid(_IID_IAudioClient)
        result = mmdevapi.ActivateAudioInterfaceAsync(
            _VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, ctypes.byref(iid_client),
            ctypes.byref(prop), handler, ctypes.byref(async_op),
        )
        if result < 0 or not async_op:
            raise OSError(f"ActivateAudioInterfaceAsync failed hr={result & 0xFFFFFFFF:#x}")
        deadline = time.monotonic() + 5
        while not state["completed"].wait(0.05):
            if stop.is_set():
                return
            if time.monotonic() >= deadline:
                raise OSError("Process-loopback activation timed out")
        if stop.is_set():
            return
        activation_result = ctypes.c_long()
        result = _vcall(async_op, _IASYNCOP_GETACTIVATERESULT, ctypes.c_long,
                        (ctypes.c_void_p, ctypes.c_void_p),
                        ctypes.byref(activation_result), ctypes.byref(audio_client))
        if result < 0 or activation_result.value < 0 or not audio_client:
            raise OSError(f"Audio activation failed hr={activation_result.value & 0xFFFFFFFF:#x}")
        flags = _AUDCLNT_STREAMFLAGS_LOOPBACK | _AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | _AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        if event_driven:
            ready = kernel32.CreateEventW(None, False, False, None)
            if not ready:
                raise _EventSetupUnavailable("Could not create audio packet event")
            flags |= _AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        result = _vcall(audio_client, _IAUDIOCLIENT_INITIALIZE, ctypes.c_long,
                        (ctypes.c_int, ctypes.c_uint32, ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p),
                        _AUDCLNT_SHAREMODE_SHARED, flags, _REFTIMES_PER_SEC, 0, ctypes.byref(fmt), None)
        if result < 0:
            if ready:
                raise _EventSetupUnavailable(f"Event-mode audio initialization failed hr={result & 0xFFFFFFFF:#x}")
            raise OSError(f"Audio client initialization failed hr={result & 0xFFFFFFFF:#x}")
        if ready:
            result = _vcall(audio_client, _IAUDIOCLIENT_SETEVENTHANDLE, ctypes.c_long,
                            (wintypes.HANDLE,), ready)
            if result < 0:
                raise _EventSetupUnavailable(f"Audio packet event registration failed hr={result & 0xFFFFFFFF:#x}")
        result = _vcall(audio_client, _IAUDIOCLIENT_GETSERVICE, ctypes.c_long,
                        (ctypes.c_void_p, ctypes.c_void_p), ctypes.byref(_guid(_IID_IAudioCaptureClient)),
                        ctypes.byref(capture_client))
        if result < 0 or not capture_client:
            raise OSError(f"Audio capture service failed hr={result & 0xFFFFFFFF:#x}")
        result = _vcall(audio_client, _IAUDIOCLIENT_START, ctypes.c_long, ())
        if result < 0:
            if ready:
                raise _EventSetupUnavailable(f"Event-mode audio start failed hr={result & 0xFFFFFFFF:#x}")
            raise OSError(f"Audio client start failed hr={result & 0xFFFFFFFF:#x}")
        started = True
        with wave.open(wav_path, "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            def wait_for_packet():
                if not ready:
                    stop.wait(.008)
                    return
                # Also wake on a bounded timeout if the endpoint disappears.
                result = kernel32.WaitForSingleObject(ready, 100)
                if result not in (_WAIT_OBJECT_0, _WAIT_TIMEOUT):
                    raise OSError("Waiting for the audio packet event failed")
            _drain_audio(capture_client, wav, stop, wait_for_packet, sample_rate, channels, on_packet)
    finally:
        if started and audio_client:
            try:
                _vcall(audio_client, _IAUDIOCLIENT_STOP, ctypes.c_long, ())
            except Exception:
                pass
        for interface in (capture_client, audio_client, async_op):
            if interface:
                try:
                    _vcall(interface, _IUNKNOWN_RELEASE, ctypes.c_ulong, ())
                except Exception:
                    pass
        if ready:
            kernel32.CloseHandle(ready)
        if handler is not None:
            _handler_release(handler.value)
        elif done:
            kernel32.CloseHandle(done)
        ole32.CoUninitialize()


class _PacketTimeline:
    """Write PCM on the capture clock, including silent gaps that have no device position."""

    def __init__(self, wav, sample_rate, channels, on_packet):
        self.wav = wav
        self.rate = sample_rate
        self.frame_bytes = channels * 2
        self.on_packet = on_packet
        # Keep QPC in integer 100ns ticks times sample rate. One sample is
        # exactly _REFTIMES_PER_SEC units on this scale.
        self.expected = None
        self.pending = None
        self.tolerance = sample_rate * (_REFTIMES_PER_SEC // 2000)  # 0.5 ms
        self.max_gap = 60 * sample_rate * _REFTIMES_PER_SEC

    def _write(self, pcm, count, flags, qpc, missing):
        if missing:
            _write_silence(self.wav, missing, self.frame_bytes)
        if pcm is None:
            _write_silence(self.wav, count, self.frame_bytes)
        else:
            self.wav.writeframesraw(pcm)
        if self.on_packet:
            start = qpc / _REFTIMES_PER_SEC - missing / self.rate if qpc else None
            self.on_packet(count + missing, start, flags | int(bool(missing)))

    def flush_pending(self, next_clock=None):
        if self.pending is None:
            return
        pcm, count, flags, qpc, gap = self.pending
        self.pending = None
        packet_end = qpc * self.rate + count * _REFTIMES_PER_SEC
        # Confirm a clock step with a subsequent reliable packet. An isolated
        # bogus timestamp must never insert silence, delete PCM or shift the
        # clock used for the following packets.
        # A second forward gap also corroborates the first one. Keep each
        # interval before its own packet if the audio stream starts twice.
        upper = self.max_gap if gap > 0 else self.tolerance
        if next_clock is not None and -self.tolerance <= next_clock - packet_end <= upper:
            self.expected = packet_end
            missing = max(0, (gap + _REFTIMES_PER_SEC // 2) // _REFTIMES_PER_SEC)
        else:
            self.expected += count * _REFTIMES_PER_SEC
            missing = 0
        self._write(pcm, count, flags, qpc, missing)

    def append(self, pcm, count, flags, qpc, position, device_gap):
        # Some Windows process-loopback endpoints report position zero for
        # every packet, even when stopping/starting a render stream creates a
        # genuine gap. Prefer a populated device position when available.
        clock = qpc * self.rate if qpc and position == 0 else None
        if self.pending is not None:
            self.flush_pending(clock)
        if clock is not None and self.expected is not None:
            gap = clock - self.expected
            if self.tolerance < abs(gap) <= self.max_gap:
                self.pending = (pcm, count, flags, qpc, gap)
                return
            if abs(gap) > self.max_gap:
                # Unusable clock jump. Keep the PCM without allocating or
                # writing an arbitrary amount of silence.
                clock = None
        self.expected = clock + count * _REFTIMES_PER_SEC if clock is not None else None
        self._write(pcm, count, flags, qpc, device_gap)


def _drain_audio(client, wav, stop, wait_for_packet, sample_rate, channels, on_packet):
    frame_bytes = channels * 2
    timeline = _PacketTimeline(wav, sample_rate, channels, on_packet)
    expected_position = None
    get_buffer = _bind_method(client, _ICAPTURE_GETBUFFER, ctypes.c_long, (ctypes.c_void_p,) * 5)
    release = _bind_method(client, _ICAPTURE_RELEASEBUFFER, ctypes.c_long, (ctypes.c_uint32,))
    data = ctypes.c_void_p()
    count, packet_flags = ctypes.c_uint32(), ctypes.c_uint32()
    position, qpc = ctypes.c_uint64(), ctypes.c_uint64()
    outputs = tuple(ctypes.byref(arg) for arg in (data, count, packet_flags, position, qpc))
    try:
        while not stop.is_set():
            result = get_buffer(client, *outputs)
            if result == _AUDCLNT_S_BUFFER_EMPTY:
                # No lease was acquired; GetBuffer will drain all pending packets after a wake.
                wait_for_packet()
                continue
            if result < 0:
                raise OSError(f"Audio buffer failed hr={result & 0xFFFFFFFF:#x}")
            try:
                if count.value:
                    reliable = not (packet_flags.value & 4)
                    missing = max(0, position.value - expected_position) if reliable and expected_position is not None else 0
                    if missing > sample_rate * 60:
                        raise OSError("Audio device clock jumped by more than one minute")
                    if packet_flags.value & _AUDCLNT_BUFFERFLAGS_SILENT:
                        pcm = None
                    elif data:
                        pcm = ctypes.string_at(data, count.value * frame_bytes)
                    else:
                        raise OSError("Audio device returned an empty PCM buffer")
                    expected_position = position.value + count.value if reliable else None
                    timeline.append(pcm, count.value, packet_flags.value, qpc.value if reliable else 0,
                                    position.value, missing)
            finally:
                result = release(client, count.value)
                if result < 0:
                    raise OSError(f"Audio buffer release failed hr={result & 0xFFFFFFFF:#x}")
            if not count.value:
                wait_for_packet()
    finally:
        timeline.flush_pending()


def find_process_id(image_name: str):
    """Return the PID of the first running process matching image_name, or None."""
    TH32CS_SNAPPROCESS = 0x2
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value or snap is None:
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        target = image_name.lower()
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        while True:
            if entry.szExeFile.lower() == target:
                return int(entry.th32ProcessID)
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                return None
    finally:
        kernel32.CloseHandle(snap)
