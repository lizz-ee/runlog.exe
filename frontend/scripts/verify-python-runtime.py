"""Validate the app-owned runtime without installing or changing packages."""
from __future__ import annotations

import argparse
import os
from importlib import metadata
from pathlib import Path
import struct
import sys

from packaging.requirements import Requirement


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requirements", type=Path, required=True)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--offline-ocr", action="store_true")
    args = parser.parse_args()
    assert sys.version_info[:2] == (3, 13) and struct.calcsize("P") == 8, "Expected private CPython 3.13 x64"
    if os.name == "nt":
        import sitecustomize
        assert getattr(sitecustomize, "RUNLOG_RUNTIME_LONG_PATHS", False), "Private long-path startup customization was not loaded"
    for line in args.requirements.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        requirement = Requirement(line)
        if requirement.marker is None or requirement.marker.evaluate():
            installed = metadata.version(requirement.name)
            assert installed in requirement.specifier, f"{requirement.name} {installed} does not satisfy {requirement.specifier}"
    assert "+cpu" in metadata.version("torch"), "Expected CPU-only PyTorch"
    if args.full:
        import fastapi, uvicorn, sqlalchemy, pydantic, anthropic, PIL, cv2, numpy, scipy, winocr, soundcard, torch, torchvision  # noqa: F401
    if args.offline_ocr:
        import easyocr
        easyocr.Reader(["en"], gpu=False, verbose=False, download_enabled=False)
    print(f"Private runtime OK: CPython {sys.version.split()[0]}, CPU torch, requirements satisfied")


if __name__ == "__main__":
    main()
