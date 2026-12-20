# Runlog source recovery

This branch reconstructs the Windows project through November 21, 2026. The original November checkout was unavailable. The recovered app builds and passes the checks below. Its binaries can differ from the November 16 build.

## Where the files came from

- Git commit `b56729a` from August 8 supplied the starting tree, assets and training fixtures.
- A November 21 snapshot supplied the Python application. A later saved change restored the final preview cache checks in `clip_samples.py`. The launcher and Python requirements match the November 19 working copy.
- The Electron files match the November 16 package manifest before subsequent edits. Saved source edits restored the React interface, Electron updates, tests and build scripts.
- Saved Rust source, file reads and edits supplied the recorder and Windows capture changes. The Cargo locks were reconciled with the recovered manifests.
- The Python lock, startup script and backend requirements match the original build hashes. The npm lock was regenerated against the recovered manifest. This build uses Electron 45.8.2, Vite 8.4.4 and TypeScript 6.0.3.

Commit `0e2c19d` preserves the recovered tree. A follow-up test change isolates HUD decoding from the separate JPEG packing operation and checks that the packing step is called. The preview tests exercise packing itself.

## Verification

| Component | Result |
| --- | --- |
| React and Electron | TypeScript and Vite built successfully. Renderer assets, desktop boundaries, backend authentication and hidden test settings passed verification. |
| Rust recorder | Optimized Windows x64 build and 23 tests passed, including synthetic GPU texture checks. |
| Python | 470 tests passed in the staging tree. The remaining OCR regression passed separately against the original training fixtures. |
| Portable app | Verified Electron resources, recorder, CPython 3.13.17, pinned dependencies, offline English OCR, FFmpeg and ffprobe. The ZIP passed an integrity check. |

The tests did not include live gameplay. The Windows build is unsigned. Extract the entire ZIP into a new folder before running `Runlog/runlog.exe`. The executable needs its neighboring files and the `resources` folder. See the [README](README.md) for source build instructions.
