"""Read RunLog's grayscale scorecard crops with the installed Tesseract 5 C API."""
import ctypes
import os
from pathlib import Path

# These are the exact CLI options used by the local stat reader. Other configs
# remain the responsibility of pytesseract, including any future options.
_CONFIGS = {
    "--psm 7": (7, ""),
    "--psm 10": (10, ""),
    "--psm 7 -c tessedit_char_whitelist=0123456789": (7, "0123456789"),
    "--psm 7 -c tessedit_char_whitelist=0123456789:": (7, "0123456789:"),
    "--psm 7 -c tessedit_char_whitelist=0123456789,:.Kk$+-": (7, "0123456789,:.Kk$+-"),
}


def crop_options(config):
    return _CONFIGS.get(config)


def installed_library(command):
    """Only opt in for the existing system install with its bundled English model."""
    if os.name != "nt" or os.environ.get("TESSDATA_PREFIX"):
        return None
    exe = Path(command)
    if not exe.is_absolute():
        return None
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        if folder := os.environ.get(key):
            install = Path(folder) / "Tesseract-OCR"
            if exe.resolve() == install / "tesseract.exe":
                dll = install / "libtesseract-5.dll"
                if dll.is_file() and (install / "tessdata" / "eng.traineddata").is_file():
                    return str(dll)
    return None


class TesseractLibrary:
    """Owned exclusively by the disposable model child, on a single thread."""

    def __init__(self, filename):
        self.data = os.fsencode(Path(filename).parent / "tessdata")
        self.lib = ctypes.CDLL(filename)
        pointer, string, integer = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        for name, inputs, output in (
            ("TessBaseAPICreate", (), pointer),
            ("TessBaseAPIDelete", (pointer,), None),
            ("TessBaseAPIInit3", (pointer, string, string), integer),
            ("TessBaseAPISetPageSegMode", (pointer, integer), None),
            ("TessBaseAPISetVariable", (pointer, string, string), integer),
            ("TessBaseAPISetImage", (pointer, string, integer, integer, integer, integer), None),
            ("TessBaseAPIGetUTF8Text", (pointer,), pointer),
            ("TessDeleteText", (pointer,), None),
        ):
            function = getattr(self.lib, name)
            function.argtypes = inputs
            function.restype = output

    def read(self, pixels, width, height, config):
        # A fresh engine per image preserves CLI defaults, dictionary state
        # and adaptation. Only the process and its loaded DLL survive the read.
        mode, whitelist = _CONFIGS[config]
        api = self.lib.TessBaseAPICreate()
        if not api:
            raise RuntimeError("Tesseract could not create a reader")
        try:
            if self.lib.TessBaseAPIInit3(api, self.data, b"eng") != 0:
                raise RuntimeError("Tesseract could not load the English model")
            self.lib.TessBaseAPISetPageSegMode(api, mode)
            if whitelist and not self.lib.TessBaseAPISetVariable(api, b"tessedit_char_whitelist", whitelist.encode("ascii")):
                raise RuntimeError("Tesseract rejected the character whitelist")
            self.lib.TessBaseAPISetImage(api, pixels, width, height, 1, width)
            result = self.lib.TessBaseAPIGetUTF8Text(api)
            if result is None:
                raise RuntimeError("Tesseract could not read the image")
            try:
                return ctypes.string_at(result).decode("utf-8")
            finally:
                self.lib.TessDeleteText(result)
        finally:
            self.lib.TessBaseAPIDelete(api)
