"""Resolve Windows hardware adapter identities for background video decoding."""
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
import uuid


class _AdapterDesc(ctypes.Structure):
    # DXGI_ADAPTER_DESC1 as returned by IDXGIAdapter1::GetDesc1.
    _fields_ = [
        ("description", wintypes.WCHAR * 128), ("vendor", wintypes.UINT),
        ("device", wintypes.UINT), ("subsystem", wintypes.UINT), ("revision", wintypes.UINT),
        ("dedicated_video", ctypes.c_size_t), ("dedicated_system", ctypes.c_size_t),
        ("shared", ctypes.c_size_t), ("luid_low", wintypes.DWORD),
        ("luid_high", wintypes.LONG), ("flags", wintypes.UINT),
    ]


def _guid(value):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)


_FACTORY6 = _guid("c1b6694f-ff09-44a9-b03c-77900a0a1d17")
_ADAPTER1 = _guid("29038f61-3839-4626-91fd-086879011a05")
_CORE_FACTORY = _guid("78ee5945-c36e-4b13-a669-005dd11c0f06")
_CORE_ADAPTER = _guid("f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e")
_POINTER = ctypes.c_void_p
_OUT = ctypes.POINTER(_POINTER)


def _method(interface, slot, result, *types):
    address = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(_POINTER))).contents[slot]
    return ctypes.WINFUNCTYPE(result, _POINTER, *types)(address)


def _hardware_desc(adapter):
    try:
        desc = _AdapterDesc()
        # IDXGIAdapter1::GetDesc1
        if _method(adapter, 10, ctypes.c_long, ctypes.POINTER(_AdapterDesc))(adapter, ctypes.byref(desc)):
            raise OSError("DXGI could not identify this adapter")
        if desc.flags & 3:  # DXGI_ADAPTER_FLAG_REMOTE or SOFTWARE
            return None
        return desc
    finally:
        _method(adapter, 2, wintypes.ULONG)(adapter)  # IUnknown::Release


def _index_for_luid(preferred, ordinary):
    # WARP/remote entries still occupy an ordinal in FFmpeg's enumeration.
    if preferred is None or preferred not in ordinary or sum(luid is not None for luid in ordinary) < 2:
        return None
    return ordinary.index(preferred)


@contextmanager
def _factory():
    # Creating the factory enumerates adapters without opening a rendering or
    # decoding device. A fresh snapshot also follows monitor/eGPU changes.
    create = ctypes.WinDLL("dxgi", winmode=0x800).CreateDXGIFactory1  # System32
    create.argtypes = (_POINTER, _OUT)
    create.restype = ctypes.c_long
    factory = _POINTER()
    if create(ctypes.byref(_FACTORY6), ctypes.byref(factory)):
        raise OSError("Windows adapter enumeration unavailable")
    try:
        yield factory
    finally:
        _method(factory, 2, wintypes.ULONG)(factory)


def _ordinary_adapters(factory):
    enumerate_adapter = _method(factory, 12, ctypes.c_long, wintypes.UINT, _OUT)
    index = 0
    while True:
        adapter = _POINTER()
        hr = enumerate_adapter(factory, index, ctypes.byref(adapter))
        if hr & 0xffffffff == 0x887a0002:  # DXGI_ERROR_NOT_FOUND ends enumeration.
            return
        if hr:
            raise OSError("DXGI could not enumerate available adapters")
        yield _hardware_desc(adapter)  # Remote/software adapters still occupy an ordinal.
        index += 1


def _query_adapter_index():
    with _factory() as factory:
        preferred = _POINTER()
        by_preference = _method(factory, 29, ctypes.c_long, wintypes.UINT, wintypes.UINT, _POINTER, _OUT)
        if by_preference(factory, 0, 2, ctypes.byref(_ADAPTER1), ctypes.byref(preferred)):
            return None
        desc = _hardware_desc(preferred)
        if desc is None:
            return None
        # EnumAdapters1 uses the original DXGI order used by FFmpeg. Its
        # index can differ from EnumAdapterByGpuPreference's ranked position.
        ordinary = [(d.luid_high, d.luid_low) if d is not None else None for d in _ordinary_adapters(factory)]
        return _index_for_luid((desc.luid_high, desc.luid_low), ordinary)


def _user_preferences(ffmpeg):
    import winreg

    paths = [ffmpeg, Path(sys.executable)]
    if ffmpeg.parent.name.casefold() == "media-tools" and ffmpeg.parent.parent.name.casefold() == "resources":
        paths.append(ffmpeg.parents[2] / "runlog.exe")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\DirectX\UserGpuPreferences") as key:
            for path in paths:
                try:
                    value, _ = winreg.QueryValueEx(key, str(path))
                except FileNotFoundError:
                    continue
                if isinstance(value, str):
                    for part in value.split(";"):
                        name, _, choice = part.partition("=")
                        if name.strip().casefold() in {"gpupreference", "specificadapter", "specificgpu"}:
                            yield name.strip().casefold(), choice.strip()
    except FileNotFoundError:
        pass


def _has_user_preference(ffmpeg):
    return any(_user_preferences(ffmpeg))


def _is_integrated(luid):
    """Read DXCoreAdapterProperty::IsIntegrated without creating a GPU device."""
    create = ctypes.WinDLL("dxcore", winmode=0x800).DXCoreCreateAdapterFactory
    create.argtypes = (_POINTER, _OUT)
    create.restype = ctypes.c_long
    factory, adapter = _POINTER(), _POINTER()
    if create(ctypes.byref(_CORE_FACTORY), ctypes.byref(factory)):
        return False
    try:
        high, low = luid
        identifier = ctypes.c_uint64((high & 0xffffffff) << 32 | low)
        get_adapter = _method(factory, 4, ctypes.c_long, _POINTER, _POINTER, _OUT)
        if get_adapter(factory, ctypes.byref(identifier), ctypes.byref(_CORE_ADAPTER), ctypes.byref(adapter)):
            return False
        try:
            value = ctypes.c_bool()
            get_property = _method(adapter, 6, ctypes.c_long, wintypes.UINT, ctypes.c_size_t, _POINTER)
            return get_property(adapter, 12, ctypes.sizeof(value), ctypes.byref(value)) == 0 and value.value
        finally:
            _method(adapter, 2, wintypes.ULONG)(adapter)
    finally:
        _method(factory, 2, wintypes.ULONG)(factory)


@dataclass(frozen=True)
class IntegratedAdapter:
    luid: tuple[int, int]
    vendor: int

    def current_index(self):
        # Display/hotplug changes can reorder adapters while a match holds the job.
        with _factory() as factory:
            for index, desc in enumerate(_ordinary_adapters(factory)):
                if desc and (desc.luid_high, desc.luid_low) == self.luid and desc.vendor == self.vendor:
                    return index
        raise OSError("The selected integrated GPU is unavailable")


def integrated_decode_adapter():
    """Resolve a positive hardware identity; callers can use CPU when no match exists."""
    if sys.platform != "win32":
        return None
    try:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or any(key != "gpupreference" or value not in ("0", "1")
                             for key, value in _user_preferences(Path(ffmpeg).resolve())):
            return None
        with _factory() as factory:
            for desc in _ordinary_adapters(factory):
                if desc:
                    luid = (desc.luid_high, desc.luid_low)
                    if _is_integrated(luid):
                        return IntegratedAdapter(luid, desc.vendor)
    except (AttributeError, ImportError, OSError):
        pass
    return None


def preferred_decode_adapter():
    """Return an explicit ordinal only for an unconfigured multi-GPU desktop."""
    if sys.platform != "win32":
        return None
    try:
        executable = shutil.which("ffmpeg")
        if executable and not _has_user_preference(Path(executable).resolve()):
            return _query_adapter_index()
    except (AttributeError, ImportError, OSError):
        pass  # Unavailable DXGI or unreadable preferences leave Windows in charge.
    return None
