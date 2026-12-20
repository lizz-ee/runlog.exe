"""Finalize recovered recording segments without replacing their source footage."""

import json
import math
from pathlib import Path
import subprocess
import threading
import uuid
import os
import struct
from contextlib import contextmanager
from tempfile import TemporaryDirectory

from . import cli_registry
from .highlight_media import run_media
from .processing_control import controlled_work_active

_normalization_lock = threading.Lock()


class AudioFinalizationPending(RuntimeError):
    """The audio writer still owns its WAV; retry after it closes."""


def sidecar_audio_path(recording_path: str) -> str:
    return str(Path(recording_path).with_suffix("")) + "_audio.wav"


def require_closed_audio(recording_path: str):
    if Path(sidecar_audio_path(recording_path) + ".recording").exists():
        raise AudioFinalizationPending("Waiting for game audio to finish saving")


def _process_snapshot(pid: int) -> tuple[str, str | None]:
    """Read liveness plus a creation identity that cannot be confused by PID reuse."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 0xFFFFFFFF:
        return "unknown", None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "dead", None
        except OSError:
            return "unknown", None
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            started = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
            return "alive", f"linux:{boot}:{started}"
        except (OSError, IndexError):
            return "alive", None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ("dead", None) if ctypes.get_last_error() == 87 else ("unknown", None)
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return "unknown", None
        if exit_code.value != 259:  # STILL_ACTIVE
            return "dead", None
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user)):
            return "alive", None
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return "alive", f"windows:{ticks}"
    finally:
        kernel.CloseHandle(handle)


def audio_writer_marker(*, video_started_at=None, sample_rate=48000, channels=2,
                        capture_scope="process") -> dict:
    _state, identity = _process_snapshot(os.getpid())
    return {"schema_version": 1, "owner_pid": os.getpid(), "owner_created_at": identity,
            "writer_token": uuid.uuid4().hex, "video_started_at": video_started_at,
            "sample_rate": sample_rate, "channels": channels, "capture_scope": capture_scope}


@contextmanager
def _exclusive_file(path: Path, *, delete_access=False):
    """Windows sharing mode zero is proof that no other handle owns the file."""
    if os.name != "nt":
        raise OSError("Exclusive audio recovery requires Windows file sharing guarantees")
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    access = 0x80000000 | 0x40000000 | (0x10000 if delete_access else 0)
    handle = kernel.CreateFileW(str(path), access, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        code = ctypes.get_last_error()
        if code in (2, 3):
            raise FileNotFoundError(str(path))
        raise OSError(code, "Recording file is busy or unavailable", str(path))
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, "r+b") as stream:
        yield stream


def _delete_locked_marker(stream):
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    delete = ctypes.c_ubyte(True)  # FILE_DISPOSITION_INFO contains a BOOLEAN.
    if not kernel.SetFileInformationByHandle(msvcrt.get_osfhandle(stream.fileno()), 4,
                                             ctypes.byref(delete), ctypes.sizeof(delete)):
        raise OSError(ctypes.get_last_error(), "Could not release recovered audio marker")


def _repair_pcm_header(stream, audio: Path) -> dict:
    """Repair only our standard PCM16 WAV layout, without loading or replacing PCM."""
    stream.seek(0)
    header = stream.read(44)
    if len(header) != 44:
        raise ValueError("Audio header is incomplete; original data has been retained")
    (riff, _size, wave, fmt, fmt_size, encoding, channels, sample_rate, byte_rate,
     block_align, bits, data, _data_size) = struct.unpack("<4sI4s4sIHHIIHH4sI", header)
    if (riff != b"RIFF" or wave != b"WAVE" or fmt != b"fmt " or fmt_size != 16 or
            encoding != 1 or data != b"data" or not 1 <= channels <= 8 or bits != 16 or
            block_align != channels * 2 or not 8000 <= sample_rate <= 192000 or
            byte_rate != sample_rate * block_align):
        raise ValueError("Audio is not a recoverable PCM16 capture; original data has been retained")
    original_size = os.fstat(stream.fileno()).st_size
    pcm_size = (original_size - 44) // block_align * block_align
    if pcm_size > 0xFFFFFFFF - 36:
        raise ValueError("Audio exceeds the recoverable WAV size")
    backup = audio.with_name(audio.name + ".recovery.json")
    if not backup.exists():
        record = {"schema_version": 1, "original_header_hex": header.hex(), "original_size": original_size}
        if pcm_size == 0 and original_size > 44:
            record["partial_frame_hex"] = stream.read(block_align).hex()
        _write_json(backup, record)
    stream.seek(4)
    stream.write(struct.pack("<I", pcm_size + 36))
    stream.seek(40)
    stream.write(struct.pack("<I", pcm_size))
    if pcm_size == 0:
        stream.truncate(44)  # Any incomplete frame was retained in the tiny backup.
    stream.flush()
    os.fsync(stream.fileno())
    return {"frames_written": pcm_size // block_align, "sample_rate": sample_rate, "channels": channels}


def reconcile_audio_marker(recording_path: str, active_audio_paths=None, *, allow_legacy_recovery=False) -> dict:
    """Recover an owned capture after a proven owner exit, under exclusive handles.

    ``active_audio_paths`` contains WAV paths currently owned by this backend.
    Supplying it attests that any other same-process WAV has no live writer.
    Legacy plaintext markers additionally require explicit recovery permission;
    without an existing exclusively opened WAV they always remain untouched.
    """
    audio = Path(sidecar_audio_path(str(Path(recording_path).resolve())))
    marker = audio.with_name(audio.name + ".recording")
    key = os.path.normcase(str(audio.resolve()))
    if active_audio_paths is not None and key in {os.path.normcase(str(Path(path).resolve())) for path in active_audio_paths}:
        return {"status": "active", "audio_path": str(audio)}
    try:
        with _exclusive_file(marker, delete_access=True) as ownership:
            raw = ownership.read(8193)
            if len(raw) > 8192:
                return {"status": "unknown_owner", "audio_path": str(audio)}
            try:
                metadata = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeError):
                metadata = None
            legacy = not isinstance(metadata, dict) or "owner_pid" not in metadata
            if legacy:
                if not allow_legacy_recovery or active_audio_paths is None:
                    return {"status": "unknown_owner", "audio_path": str(audio)}
                metadata = {}
                reason = "legacy_exclusive_file"
            else:
                pid = metadata.get("owner_pid")
                state, identity = _process_snapshot(pid)
                expected = metadata.get("owner_created_at")
                if state == "dead":
                    reason = "owner_exited"
                elif state == "alive" and identity and expected and identity != expected:
                    reason = "owner_pid_reused"
                elif (state == "alive" and identity and identity == expected and pid == os.getpid()
                      and active_audio_paths is not None):
                    reason = "current_process_has_no_writer"
                else:
                    return {"status": "active" if state == "alive" and identity and identity == expected else "unknown_owner",
                            "audio_path": str(audio)}
            try:
                with _exclusive_file(audio) as wav:
                    recovered = _repair_pcm_header(wav, audio)
            except FileNotFoundError:
                if legacy:
                    return {"status": "unknown_owner", "audio_path": str(audio)}
                recovered = {"frames_written": 0, "sample_rate": metadata.get("sample_rate", 48000),
                             "channels": metadata.get("channels", 2)}
            timing_path = audio.with_name(audio.name + ".timing.json")
            timing = {}
            try:
                if timing_path.stat().st_size <= 65536:
                    timing = json.loads(timing_path.read_text(encoding="utf-8"))
                    if not isinstance(timing, dict):
                        timing = {}
            except (OSError, ValueError):
                pass
            first = timing.get("first_sample_at")
            started = timing.get("video_started_at", metadata.get("video_started_at"))
            known_clock = (isinstance(first, (float, int)) and not isinstance(first, bool) and math.isfinite(first)
                           and isinstance(started, (float, int)) and not isinstance(started, bool) and math.isfinite(started))
            has_samples = recovered["frames_written"] > 0
            timing.update(recovered, schema_version=1, recovered=True, recovery_reason=reason, active=False,
                          complete=False, clock_unknown=not known_clock,
                          usable_for_mux=has_samples and known_clock,
                          first_sample_at=first if known_clock else None, video_started_at=started,
                          capture_scope=(timing.get("capture_scope") or metadata.get("capture_scope", "unknown")) if has_samples else "off")
            if not known_clock:
                timing.update(timestamp_source="unknown_after_crash", error="Recovered audio has no reliable synchronization clock")
            if not has_samples:
                timing.update(error="Capture ended before any audio samples were saved", capture_scope="off")
            _write_json(timing_path, timing)
            _delete_locked_marker(ownership)
            return {"status": "recovered" if has_samples else "audio_off", "audio_path": str(audio),
                    "frames_written": recovered["frames_written"], "clock_unknown": not known_clock,
                    "usable_for_mux": has_samples and known_clock, "warning": timing.get("error")}
    except FileNotFoundError:
        return {"status": "absent", "audio_path": str(audio)}
    except (OSError, ValueError, TypeError) as error:
        return {"status": "unavailable", "audio_path": str(audio), "warning": str(error)}


def _capture_child(folder: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).name != name or "/" in name or "\\" in name:
        raise ValueError("Recording media must be a filename in its capture folder")
    path = (folder / name).resolve()
    if not path.is_relative_to(folder):
        raise ValueError("Recording media is outside its capture folder")
    return path


def _probe(path: Path) -> dict:
    result = run_media(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height,duration", "-of", "json", str(path)],
        text=True, timeout=15,
    )
    if result.returncode:
        raise ValueError(f"Cannot read recording segment {path.name}")
    data = json.loads(result.stdout)
    video = next((stream for stream in data.get("streams", []) if stream.get("codec_type") == "video"), None)
    duration = float((video or {}).get("duration") or data.get("format", {}).get("duration", 0))
    if not video or not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"Recording segment {path.name} has no valid video")
    width, height = int(video["width"]), int(video["height"])
    if not 2 <= width <= 8192 or not 2 <= height <= 8192:
        raise ValueError("Recording segment geometry exceeds the supported bounds")
    return {"duration": duration, "width": width, "height": height,
            "has_audio": any(stream.get("codec_type") == "audio" for stream in data.get("streams", []))}


def _write_json(path: Path, value: dict):
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _run_ffmpeg(command: list[str], timeout: float):
    if controlled_work_active():
        # The match gate owns this child and can retry its private output. The
        # capture thread's separate abort registry must not race that retry.
        result = run_media(command, timeout=timeout)
        if result.returncode:
            raise RuntimeError("Recording preparation failed: " +
                               result.stderr.decode("utf-8", errors="replace")[-500:])
        return
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    cli_registry.register(process)
    try:
        _stdout, stderr = process.communicate(timeout=timeout)
        if process.returncode:
            raise RuntimeError("Could not join recovered video: " + stderr.decode("utf-8", errors="replace")[-500:])
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.communicate()
        raise RuntimeError("Joining recovered video timed out") from error
    finally:
        cli_registry.unregister(process)


def normalize_recording_segments(recording_path: str) -> str:
    """Join variable-size video segments in the background media lane.

    Segment offsets use the source capture clock. Black padding represents gaps
    instead of shifting later events or silently inventing frames for them.
    """
    canonical = Path(recording_path).resolve()
    manifest = Path(str(canonical) + ".segments.json")
    if not manifest.is_file():
        return str(canonical)
    with _normalization_lock:
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        folder = canonical.parent
        if metadata.get("incomplete"):
            raise ValueError("Recording recovery is incomplete. Original footage has been retained.")
        if metadata.get("joined_path"):
            existing = _capture_child(folder, metadata["joined_path"])
            if existing.is_file():
                _probe(existing)
                return str(existing)

        segments = metadata.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError("Recording has no recovery segments")
        if len(segments) > 256:
            raise ValueError("Recording has too many recovery segments")

        inputs = []
        for segment in segments:
            source = _capture_child(folder, segment["path"])
            if source.suffix.lower() != ".mp4":
                raise ValueError("Recording segment is outside its capture folder")
            info = _probe(source)
            inputs.append((source, info))
        if inputs[0][0] != canonical:
            raise ValueError("Recording manifest does not start with its canonical source")
        if len(segments) == 1:
            return str(canonical)
        width = inputs[0][1]["width"] // 2 * 2
        height = inputs[0][1]["height"] // 2 * 2
        temporary = folder / f"{canonical.stem}_joining_{uuid.uuid4().hex}.mp4"
        destination = folder / f"{canonical.stem}_complete.mp4"
        index = 1
        while destination.exists():
            destination = folder / f"{canonical.stem}_complete_{index}.mp4"
            index += 1
        try:
            # Normalize one source at a time. A long series of display changes
            # must not open a decoder and allocate frame buffers for every part.
            with TemporaryDirectory(prefix=".recovered_", dir=folder) as staging_name:
                staging = Path(staging_name)
                listing = []
                expected_duration = 0.0
                for part, ((source, info), segment) in enumerate(zip(inputs, segments)):
                    offset = float(segment.get("offset_seconds", expected_duration))
                    if not math.isfinite(offset) or offset < 0:
                        raise ValueError("Invalid recording segment offset")
                    if offset + info["duration"] > 21600:
                        raise ValueError("Recovered recording exceeds the six-hour processing limit")
                    # Quantize each absolute boundary, rather than accumulating
                    # a frame of rounding error after every recovery.
                    start = round(offset * 30) / 30
                    end = round((offset + info["duration"]) * 30) / 30
                    if end <= expected_duration:
                        continue  # Already covered by an earlier source.
                    gap = max(0.0, start - expected_duration)
                    overlap = max(0.0, expected_duration - start)
                    part_duration = end - expected_duration
                    video_filter = (
                        f"trim=start={overlap:.6f},setpts=PTS-STARTPTS,"
                        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                        f"fps=30,tpad=start_duration={gap:.6f}:start_mode=add,"
                        f"tpad=stop_duration=0.1:stop_mode=clone"
                    )
                    normalized = staging / f"part_{part:04d}.mp4"
                    _run_ffmpeg([
                        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y", "-threads", "1", "-filter_threads", "1",
                        "-i", str(source), "-an", "-vf", video_filter, "-c:v", "libx264",
                        "-preset", "veryfast", "-crf", "20", "-threads", "1", "-pix_fmt", "yuv420p",
                        "-t", f"{part_duration:.6f}", "-r", "30", "-video_track_timescale", "90000", str(normalized),
                    ], max(60, min(21600, part_duration * 8)))
                    if abs(_probe(normalized)["duration"] - part_duration) > 0.05:
                        raise RuntimeError("Recovered segment does not match its capture clock")
                    expected_duration = end
                    listing.append(f"file '{normalized.name}'")
                playlist = staging / "parts.ffconcat"
                playlist.write_text("\n".join(listing) + "\n", encoding="utf-8")
                _run_ffmpeg([
                    "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(playlist), "-c", "copy", "-movflags", "+faststart", str(temporary),
                ], max(300, expected_duration * 2))
            output = _probe(temporary)
            if abs(output["duration"] - expected_duration) > max(0.25, len(inputs) / 15):
                raise RuntimeError("Recovered video duration does not match its capture timeline")
            if (output["width"], output["height"]) != (width, height):
                raise RuntimeError("Recovered video geometry could not be verified")
            temporary.replace(destination)
            metadata.update(joined_path=destination.name, normalized_duration_seconds=output["duration"])
            _write_json(manifest, metadata)
            return str(destination)
        finally:
            temporary.unlink(missing_ok=True)


def remember_review_path(recording_path: str, review_path: str):
    """Persist the derived review path while retaining the canonical identity."""
    canonical, review = Path(recording_path).resolve(), Path(review_path).resolve()
    if canonical.parent != review.parent or canonical == review:
        raise ValueError("Review recording must be a separate file in its capture folder")
    with _normalization_lock:
        manifest = Path(str(canonical) + ".segments.json")
        if manifest.exists():
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
        else:
            info = _probe(canonical)
            timing_path = Path(sidecar_audio_path(str(canonical)) + ".timing.json")
            timing = json.loads(timing_path.read_text(encoding="utf-8")) if timing_path.exists() else {}
            metadata = {"schema_version": 1, "segments": [{
                "path": canonical.name, "offset_seconds": 0.0,
                "started_at": timing.get("video_started_at"),
                "geometry": {"output_width": info["width"], "output_height": info["height"]},
            }]}
        metadata.update(joined_path=review.name, normalized_duration_seconds=_probe(review)["duration"])
        _write_json(manifest, metadata)
