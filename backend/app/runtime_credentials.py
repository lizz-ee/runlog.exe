"""User-bound Windows DPAPI credentials, independent of Chromium profile writes."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import os
import re
import sys


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is unavailable")
    if not data or len(data) > 4096:
        raise ValueError("Invalid credential data size")
    source_buffer = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = _Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    function.restype = wintypes.BOOL
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    try:
        # User scope (no LOCAL_MACHINE flag), with UI explicitly forbidden.
        if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if output.pbData:
            kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def protect_for_current_user(secret: bytes) -> str:
    return base64.b64encode(_crypt(secret, decrypt=False)).decode("ascii")


def unprotect_for_current_user(protected: str) -> bytes:
    return _crypt(base64.b64decode(protected, validate=True), decrypt=True)


def main():
    try:
        data = sys.stdin.buffer.read(4097)
        if len(data) > 4096 or len(sys.argv) != 2:
            raise ValueError("Invalid input")
        if sys.argv[1] == "protect":
            if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", data):
                raise ValueError("Invalid credential")
            output = protect_for_current_user(data).encode("ascii")
        elif sys.argv[1] == "unprotect":
            output = unprotect_for_current_user(data.decode("ascii"))
            if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", output):
                raise ValueError("Invalid credential")
        else:
            raise ValueError("Invalid action")
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    except Exception as error:
        # Never include secret input, protected bytes, or exception payloads.
        sys.stderr.write(f"Credential protection failed: {type(error).__name__}\n")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
