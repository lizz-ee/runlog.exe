"""Remove build-only files from a contained, app-owned portable runtime."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("runtime_root", type=Path)
    args = parser.parse_args()
    root = args.runtime_root.resolve()
    expected_parent = Path(__file__).resolve().parents[1] / ".runtime"
    assert root.parent == expected_parent, "Runtime must stay inside frontend/.runtime"
    assert root.name == "python" or root.name.startswith("python-staging-"), "Unexpected runtime directory"
    # CPython supports the extended Windows path form even when PowerShell 5
    # cannot enumerate generated SDK filenames longer than MAX_PATH.
    root = Path("\\\\?\\" + str(root))
    site = root / "Lib" / "site-packages"
    removals = [site / "torch" / "include", site / "torch" / "share" / "cmake", site / "torch" / "test", site / "numpy" / "_core" / "include", root / "Lib" / "test"]
    for package in ("numpy", "scipy", "skimage", "networkx", "sympy", "torchvision", "easyocr"):
        directory = site / package
        if directory.exists():
            removals.extend(path for path in directory.rglob("tests") if path.is_dir())
    removals.extend(path for path in root.rglob("__pycache__") if path.is_dir())
    removed_bytes = 0
    for directory in sorted(set(removals), key=lambda path: len(path.parts)):
        if not directory.exists():
            continue
        assert directory.is_relative_to(root), "Refusing to remove outside the private runtime"
        for file in directory.rglob("*"):
            if file.is_file():
                removed_bytes += file.stat().st_size
                if file.name.lower().startswith(("license", "copying", "notice")):
                    destination = root / "third-party-notices" / file.relative_to(root)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file, destination)
        shutil.rmtree(directory)
    print(f"Removed {removed_bytes / 1024**2:.1f} MiB of headers, CMake files, tests and bytecode; DLLs and licenses retained")


if __name__ == "__main__":
    main()
