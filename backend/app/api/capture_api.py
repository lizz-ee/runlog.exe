"""
REST endpoints for the AutoCapture engine.

Mounted at /api/capture by the API router.
Provides start/stop/status/frame endpoints for the singleton capture engine.
"""

import os
import subprocess
import mimetypes
import threading
import json
import re
from pathlib import Path
from contextlib import contextmanager, nullcontext
import tempfile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, JSONResponse
from pydantic import BaseModel, field_validator

from ..capture import AutoCapture
from ..config import _STORAGE_DIR

router = APIRouter()


@router.get("/profile")
def capture_profile():
    from ..game_profiles import get_game_profile
    return get_game_profile()


@router.put("/profile")
def update_capture_profile(profile: dict):
    from ..game_profiles import install_game_profile
    with _engine_lock:
        with _engine._recording_lock if _engine else nullcontext():
            if _engine and _engine._recording:
                raise HTTPException(status_code=409, detail="Finish the current capture before updating its profile")
            try:
                updated = install_game_profile(profile)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error))
            if _engine:
                _engine.restart_recorder()
            return updated


@router.post("/profile/rollback")
def rollback_capture_profile():
    from ..game_profiles import rollback_game_profile
    with _engine_lock:
        with _engine._recording_lock if _engine else nullcontext():
            if _engine and _engine._recording:
                raise HTTPException(status_code=409, detail="Finish the current capture before restoring its profile")
            try:
                restored = rollback_game_profile()
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error))
            if _engine:
                _engine.restart_recorder()
            return restored

# -- Module-level singleton --------------------------------------------

_engine: AutoCapture | None = None
_engine_lock = threading.Lock()

# Large media files (recordings, clips) use the configurable storage path.
# This defaults to AppData but can be set to any directory (e.g. D:\RunLog)
# via the "storage_path" setting in settings.json.
RECORDINGS_DIR = os.path.join(_STORAGE_DIR, "recordings")
CLIPS_DIR = os.path.join(_STORAGE_DIR, "clips")

# TTL cache for clip list — avoids hundreds of filesystem syscalls per request
import time as _time
_clips_cache: dict = {"data": None, "ts": 0}
_CLIPS_CACHE_TTL = 10  # seconds


def invalidate_clips_cache():
    """Call after any clip creation, deletion, or keep operation."""
    _clips_cache["data"] = None
    _clips_cache["ts"] = 0


def _safe_path(base_dir: str, user_path: str) -> str:
    """Resolve user_path under base_dir, rejecting traversal attempts."""
    from pathlib import Path
    base = Path(base_dir).resolve()
    resolved = (base / user_path).resolve()
    if not resolved.is_relative_to(base):
        raise HTTPException(status_code=400, detail="Invalid path")
    return str(resolved)


def _media_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def _sprite_metadata(filepath: str) -> tuple[int | None, int | None, int | None]:
    """Return sprite grid metadata, rebuilding the sidecar for existing sprites if needed."""
    import json as _json
    import math

    sprite_meta_path = filepath.replace(".mp4", "_sprite.json")
    try:
        with open(sprite_meta_path) as mf:
            meta = _json.load(mf)
        return meta["cols"], meta["rows"], meta["frames"]
    except (FileNotFoundError, KeyError, ValueError, _json.JSONDecodeError):
        pass

    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration', '-of', 'csv=p=0', filepath],
            capture_output=True, text=True, timeout=5
        )
        dur = float(probe.stdout.strip())
        frames = min(300, max(30, int(dur * 3)))
        cols = min(10, frames)
        rows = math.ceil(frames / cols)
        try:
            with open(sprite_meta_path, "w") as mf:
                _json.dump({"cols": cols, "rows": rows, "frames": frames}, mf)
        except Exception:
            pass
        return cols, rows, frames
    except Exception:
        return None, None, None


def _recording_asset_payload(filepath: str, serve_path: str) -> dict:
    thumb_path = filepath.replace(".mp4", "_thumb.jpg")
    sprite_path = filepath.replace(".mp4", "_sprite.jpg")
    thumb_serve = serve_path.replace(".mp4", "_thumb.jpg")
    sprite_serve = serve_path.replace(".mp4", "_sprite.jpg")

    thumb_exists = os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 5000
    sprite_exists = os.path.exists(sprite_path) and os.path.getsize(sprite_path) > 5000
    sprite_cols, sprite_rows, sprite_frames = (None, None, None)
    if sprite_exists:
        sprite_cols, sprite_rows, sprite_frames = _sprite_metadata(filepath)

    return {
        "thumbnail": thumb_serve if thumb_exists else None,
        "sprite": sprite_serve if sprite_exists else None,
        "sprite_cols": sprite_cols,
        "sprite_rows": sprite_rows,
        "sprite_frames": sprite_frames,
    }


def _get_engine() -> AutoCapture:
    """Return the singleton, or raise 409 if not yet started."""
    if _engine is None:
        raise HTTPException(
            status_code=409,
            detail="Capture engine not started. POST /api/capture/start first.",
        )
    return _engine


def ensure_engine_started() -> AutoCapture:
    """Create/start the backend-owned capture engine exactly once."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = AutoCapture(
                recordings_dir=RECORDINGS_DIR,
                clips_dir=CLIPS_DIR,
            )
        _engine.start()
        return _engine


def shutdown_engine():
    """Stop the singleton during an intentional backend shutdown."""
    global _engine
    with _engine_lock:
        if _engine is not None:
            _engine.stop()
            _engine = None


# -- Endpoints ---------------------------------------------------------

@router.post("/start")
def capture_start():
    """Compatibility endpoint; capture normally starts with the backend."""
    engine = ensure_engine_started()
    return JSONResponse(content=engine.get_status())


@router.post("/stop")
def capture_stop():
    """Stop the capture engine and all recording/detection."""
    # start() creates new worker pools. Finish stopping the previous engine
    # generation before another API request can start it again.
    with _engine_lock:
        status = _get_engine().stop()
    return JSONResponse(content=status)


@router.get("/desktop-status")
def desktop_status():
    """Status sampled by Electron even when its dashboard is hidden."""
    if _engine is None:
        return JSONResponse(content={"active": False, "recording": False, "window_found": False,
                                     "queue_size": 0, "processing_items": []})
    return JSONResponse(content=_engine.get_desktop_status())


@router.get("/status")
def capture_status():
    """Return current capture engine state."""
    if _engine is None:
        from ..api.settings_api import get_config_value
        return JSONResponse(content={
            "active": False,
            "recording": False,
            "recording_seconds": 0,
            "recording_path": None,
            "recording_state": "idle",
            "recording_backend": "none",
            "recording_health": "idle",
            "recording_capture_fps": 0,
            "recording_submitted_fps": 0,
            "recording_capture_fps_recent": 0,
            "recording_submitted_fps_recent": 0,
            "recording_captured_frames": 0,
            "recording_submitted_frames": 0,
            "recording_dropped_frames": 0,
            "recording_progress_age": None,
            "queue_size": 0,
            "processing_phase": None,
            "processing_items": [],
            "status_counts": {},
            "resumed_count": 0,
            "capture_mode": "none",
            "capture_error": None,
            "audio_capture_active": False,
            "audio_capture_path": None,
            "audio_capture_error": None,
            "capture_resolution": None,
            "wgc_delivery_cap_fps": None,
            "wgc_delivery_mode": None,
            "has_frame": False,
            "preview_sequence": 0,
            "window_found": False,
            "last_detection": None,
            "detection_count": 0,
            "last_result": None,
            "auto_p1": get_config_value("auto_p1") if get_config_value("auto_p1") is not None else True,
            "auto_p2": get_config_value("auto_p2") if get_config_value("auto_p2") is not None else True,
            "processing_guard_mode": get_config_value("processing_guard_mode") or "recording",
            "processing_guard_active": False,
            "pause_processing_while_game_running": get_config_value("pause_processing_while_game_running") if get_config_value("pause_processing_while_game_running") is not None else True,
            "processing_paused_for_game": False,
            "processing_paused_for_recording": False,
            "selected_crew_size": None,
            "storage_warning": None,
        })
    return JSONResponse(content=_engine.get_status())


@router.get("/frame")
def capture_frame():
    """Return the latest detection frame as JPEG. All overlays are CSS now."""
    engine = _get_engine()
    jpeg = engine.get_latest_frame_jpeg()
    if jpeg is None:
        raise HTTPException(status_code=404, detail="No frame available yet.")
    return Response(content=jpeg, media_type="image/jpeg")


@router.get("/thumbnail/{filename:path}")
def serve_thumbnail(filename: str):
    """Serve a recording thumbnail image from the run's clips folder."""
    from fastapi.responses import FileResponse
    # Thumbnails live next to the recording: clips/run_xxx/run_xxx_thumb.jpg
    run_tag = os.path.basename(filename).replace("_thumb.jpg", "")
    thumb_path = _safe_path(CLIPS_DIR, os.path.join(run_tag, os.path.basename(filename)))
    if os.path.exists(thumb_path):
        return FileResponse(thumb_path, media_type="image/jpeg")
    # Fallback: direct path in clips dir
    clips_path = _safe_path(CLIPS_DIR, filename)
    if os.path.exists(clips_path):
        return FileResponse(clips_path, media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="Thumbnail not found")


@router.get("/recording/assets/{filepath:path}")
def recording_assets(filepath: str):
    """Return backend-confirmed thumbnail/sprite metadata for a kept full recording."""
    full_path = _safe_path(CLIPS_DIR, filepath)
    if not os.path.exists(full_path) or not full_path.lower().endswith(".mp4"):
        raise HTTPException(status_code=404, detail="Recording not found")
    payload = _recording_asset_payload(full_path, filepath.replace("\\", "/"))
    if (
        _engine
        and not _engine._processing_gate_active()
        and (
            payload["thumbnail"] is None
            or payload["sprite"] is None
            or payload["sprite_cols"] is None
            or payload["sprite_rows"] is None
            or payload["sprite_frames"] is None
        )
    ):
        _engine._generate_recording_assets(full_path, background=True)
    return JSONResponse(content=payload)


@router.get("/clips")
def list_clips():
    """List all highlight clips with metadata.

    Filename format: clip_YYYYMMDD_HHMMSS_type_N.mp4
    The YYYYMMDD_HHMMSS matches the recording timestamp, which links
    clips to runs via the run's date field.
    """
    # Return cached result if fresh
    if _clips_cache["data"] is not None and (_time.time() - _clips_cache["ts"]) < _CLIPS_CACHE_TTL:
        return JSONResponse(content={"clips": _clips_cache["data"]})

    import re
    clips = []
    if os.path.exists(CLIPS_DIR):
        # Walk run subfolders: clips/run_YYYYMMDD_HHMMSS/
        for run_folder in sorted(os.listdir(CLIPS_DIR), reverse=True):
            if run_folder.startswith(".runlog-highlights-"):
                continue  # A worker can discard its private staging directory at any time.
            run_folder_path = os.path.join(CLIPS_DIR, run_folder)
            if not os.path.isdir(run_folder_path):
                # Legacy flat clip — handle for backwards compat
                if run_folder.startswith("clip_") and run_folder.endswith(".mp4") and "_4k" not in run_folder:
                    _add_clip_entry(clips, CLIPS_DIR, run_folder, run_folder=None)
                continue
            for f in sorted(os.listdir(run_folder_path)):
                # Only list true clips (clip_*.mp4); exclude the full run recording (run_*.mp4) and 4K variants.
                if f.startswith("clip_") and f.endswith(".mp4") and "_4k" not in f:
                    _add_clip_entry(clips, run_folder_path, f, run_folder=run_folder)
    _clips_cache["data"] = clips
    _clips_cache["ts"] = _time.time()
    return JSONResponse(content={"clips": clips})


def _add_clip_entry(clips: list, folder: str, filename: str, run_folder: str | None = None):
    """Helper to build a clip metadata entry."""
    import re
    filepath = os.path.join(folder, filename)
    size_mb = os.path.getsize(filepath) / (1024 * 1024)

    ts_match = re.match(r'clip_(\d{8}_\d{6})_', filename)
    run_timestamp = ts_match.group(1) if ts_match else None

    clip_type = "highlight"
    if "close_call" in filename:
        clip_type = "close_call"
    else:
        known_types = ("pvp_kill", "combat", "kill", "death", "loot", "extraction", "funny", "highlight", "custom")
        matched = False
        for t in known_types:
            if f"_{t}_" in filename:
                clip_type = t
                matched = True
                break
        # Custom named clips: extract name between timestamp and trailing number
        # e.g., clip_20260320_215004_sick_triple_kill_1.mp4 → "sick triple kill"
        if not matched:
            import re
            name_match = re.match(r'clip_\d{8}_\d{6}_(.+?)_\d+\.mp4', filename.split('/')[-1])
            if name_match:
                clip_type = name_match.group(1).replace('_', ' ')

    thumb_name = filename.replace(".mp4", "_thumb.jpg")
    thumb_exists = os.path.exists(os.path.join(folder, thumb_name))

    sprite_name = filename.replace(".mp4", "_sprite.jpg")
    sprite_exists = os.path.exists(os.path.join(folder, sprite_name))

    # Get sprite grid dimensions from sidecar metadata (no ffprobe needed)
    sprite_cols, sprite_rows, sprite_frames = None, None, None
    if sprite_exists:
        sprite_cols, sprite_rows, sprite_frames = _sprite_metadata(filepath)

    # For serving, use run_folder/filename path if in subfolder
    serve_path = f"{run_folder}/{filename}" if run_folder else filename
    thumb_serve = f"{run_folder}/{thumb_name}" if run_folder else thumb_name
    sprite_serve = f"{run_folder}/{sprite_name}" if run_folder else sprite_name

    clips.append({
        "filename": serve_path,
        "size_mb": round(size_mb, 1),
        "type": clip_type,
        "run_timestamp": run_timestamp,
        "run_folder": run_folder,
        "created": os.path.getmtime(filepath),
        "thumbnail": thumb_serve if thumb_exists else None,
        "sprite": sprite_serve if sprite_exists else None,
        "sprite_cols": sprite_cols,
        "sprite_rows": sprite_rows,
        "sprite_frames": sprite_frames,
    })


@router.get("/clips/{filepath:path}")
def serve_clip(filepath: str, request: Request):
    """Serve a clip file with HTTP range request support for browser playback.

    Supports both flat (legacy) and subfolder paths: clips/file.mp4 or clips/run_xxx/file.mp4
    """
    from starlette.responses import StreamingResponse

    full_path = _safe_path(CLIPS_DIR, filepath)
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Clip not found")

    from fastapi.responses import FileResponse
    if not full_path.lower().endswith(".mp4"):
        return FileResponse(full_path, media_type=_media_type(full_path))

    file_size = os.path.getsize(full_path)
    range_header = request.headers.get("range")

    if range_header:
        range_spec = range_header.replace("bytes=", "")
        parts = range_spec.split("-")
        start = int(parts[0]) if parts[0] else 0
        end = int(parts[1]) if parts[1] else file_size - 1
        end = min(end, file_size - 1)
        if start > end or start < 0:
            raise HTTPException(status_code=416, detail="Invalid range")
        content_length = end - start + 1

        def iterfile():
            with open(full_path, "rb") as f:
                f.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = f.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            iterfile(),
            status_code=206,
            media_type="video/mp4",
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(content_length),
            },
        )

    return FileResponse(full_path, media_type="video/mp4")


class RecordingAction(BaseModel):
    filename: str
    run_id: int | None = None

    @field_validator("filename")
    @classmethod
    def validate_capture_filename(cls, value):
        if (not value or os.path.basename(value) != value or "\x00" in value
                or not value.endswith((".mp4", ".stats.json"))):
            raise ValueError("A capture filename without directories is required")
        return value


@router.post("/recording/keep")
def keep_recording(body: RecordingAction):
    """Mark a recording to be kept (already in clips folder — just links to run)."""
    filename = body.filename
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")

    if not filename.endswith(".mp4"):
        raise HTTPException(status_code=400, detail="Only video recordings can be kept as playable media")
    run_tag = filename.removesuffix(".mp4")
    filepath = _safe_path(CLIPS_DIR, os.path.join(run_tag, filename))
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Recording not found")

    # Store recording path on the run record
    if body.run_id:
        from ..database import SessionLocal
        from ..models import Run
        db = SessionLocal()
        try:
            run = db.query(Run).filter(Run.id == body.run_id).first()
            if run:
                run.recording_path = filepath
                db.commit()
        finally:
            db.close()

    # Remove from processing queue UI
    if _engine:
        _engine._generate_recording_assets(filepath)
        _engine.remove_processing_item(filename)

    invalidate_clips_cache()
    return JSONResponse(content={"status": "kept", "path": filepath})


@router.post("/recording/delete")
def delete_recording(body: RecordingAction):
    """Delete a recording permanently."""
    filename = body.filename
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")

    import shutil
    run_tag = filename.removesuffix(".stats.json").removesuffix(".mp4")
    run_dir = _safe_path(CLIPS_DIR, run_tag)
    if os.path.normcase(run_dir) == os.path.normcase(os.path.abspath(CLIPS_DIR)):
        raise HTTPException(status_code=400, detail="A run directory is required")
    engine = _engine
    folder = Path(run_dir)
    capture_names = (run_tag + ".mp4", run_tag + ".stats.json")
    with engine._recording_lock if engine else nullcontext():
        if engine and engine._recording_path and Path(engine._recording_path).parent == folder:
            raise HTTPException(status_code=409, detail="This capture is still active")
        with engine._p2_active_lock if engine else nullcontext():
            if engine:
                if (any(Path(source).parent == folder for source in engine._p1_processing)
                        or any(Path(source).parent == folder for source, _ in engine._p2_processing)):
                    raise HTTPException(status_code=409, detail="This capture is being processed")
                with engine._processing_lock:
                    if any(item["file"] in capture_names and item["status"] not in ("error", "phase1_done", "done", "queued")
                           for item in engine._processing_items):
                        raise HTTPException(status_code=409, detail="This capture is being processed")
            if folder.is_dir():
                shutil.rmtree(folder)
            if engine:
                # Both evidence formats share this folder. Block queued workers
                # before releasing their ownership lock.
                engine._dismissed_files.update(capture_names)

    # Remove from processing queue UI
    if engine:
        for name in capture_names:
            engine.dismiss_item(name)

    invalidate_clips_cache()
    return JSONResponse(content={"status": "deleted"})


@router.post("/recording/retry")
def retry_recording(body: RecordingAction):
    """Retry a failed recording. Resumes from where it left off (skips Phase 1 if already done)."""
    filename = body.filename
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")
    if _engine:
        success = _engine.retry_processing(filename)
        if success:
            return JSONResponse(content={"status": "retrying"})
    raise HTTPException(status_code=400, detail="Could not retry")


@router.post("/recording/dismiss")
def dismiss_recording(body: RecordingAction):
    """Remove an item from the processing queue without running any processing."""
    filename = body.filename
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")
    if _engine:
        _engine.dismiss_item(filename)
    return JSONResponse(content={"status": "dismissed"})


@router.post("/recording/dismiss-failed")
def dismiss_all_failed():
    """Remove all failed/error items from the processing queue."""
    if _engine:
        _engine.dismiss_all_failed()
    return JSONResponse(content={"status": "dismissed"})


class AutoPhaseUpdate(BaseModel):
    phase: int   # 1 or 2
    enabled: bool


@router.post("/auto-phase")
def set_auto_phase(body: AutoPhaseUpdate):
    """Enable or disable auto-run for Phase 1 or Phase 2."""
    if body.phase not in (1, 2):
        raise HTTPException(status_code=400, detail="phase must be 1 or 2")
    if _engine:
        _engine.set_auto_phase(body.phase, body.enabled)
    return JSONResponse(content={"status": "ok", "phase": body.phase, "enabled": body.enabled})


@router.post("/open-folder")
def open_run_folder(body: dict):
    """Open a run's clips folder in the system file explorer."""
    import subprocess
    folder = body.get("folder")
    if folder:
        folder_path = _safe_path(CLIPS_DIR, folder)
    else:
        folder_path = CLIPS_DIR

    if not os.path.isdir(folder_path):
        os.makedirs(folder_path, exist_ok=True)

    # Open in Windows Explorer
    subprocess.Popen(['explorer', folder_path.replace('/', '\\')])
    return JSONResponse(content={"status": "opened", "path": folder_path})


@router.get("/folder-size/{folder}")
def get_folder_size(folder: str):
    """Get the total size of a run's clips folder in MB."""
    folder_path = _safe_path(CLIPS_DIR, folder)
    if not os.path.isdir(folder_path):
        return JSONResponse(content={"size_mb": 0})
    total = sum(
        os.path.getsize(os.path.join(dirpath, f))
        for dirpath, _, filenames in os.walk(folder_path)
        for f in filenames
    )
    return JSONResponse(content={"size_mb": round(total / (1024 * 1024), 1)})


@router.post("/clip/delete")
def delete_clip(body: dict):
    """Delete a single clip file and its thumbnail."""
    filename = body.get("filename")
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")

    filepath = _safe_path(CLIPS_DIR, filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Clip not found")

    os.remove(filepath)

    # Also remove thumbnail, sprite, and any related assets
    for suffix in ("_thumb.jpg", "_sprite.jpg", "_sprite.json"):
        asset_path = filepath.replace(".mp4", suffix)
        if os.path.exists(asset_path):
            os.remove(asset_path)

    invalidate_clips_cache()
    return JSONResponse(content={"status": "deleted", "filename": filename})


@router.get("/recording/cleanup-pending")
def get_pending_recording_cleanups():
    """Expose retryable run IDs without leaking paths or modifying staged files."""
    root = Path(CLIPS_DIR).resolve()
    if not root.is_dir():
        return JSONResponse(content={"run_ids": []})
    run_ids = []
    for candidate in root.glob(".runlog-delete-*.json"):
        match = re.fullmatch(r"\.runlog-delete-([1-9]\d{0,18})\.json", candidate.name)
        if match is None:
            continue
        run_id = int(match.group(1))
        if run_id > 9223372036854775807:
            continue
        try:
            if _load_pending_recording_deletion(run_id) is not None:
                run_ids.append(run_id)
        except HTTPException:
            continue  # Invalid tickets never authorize discovery or cleanup.
    return JSONResponse(content={"run_ids": sorted(run_ids)})


@router.post("/recording/delete-kept")
def delete_kept_recording(body: dict):
    """Delete a kept full recording and clear recording_path on the run."""
    run_id = body.get("run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        raise HTTPException(status_code=400, detail="A positive integer run_id is required")

    from ..database import SessionLocal
    from ..models import Run
    db = SessionLocal()
    try:
        run = db.query(Run).filter(Run.id == run_id).first()
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        pending = _load_pending_recording_deletion(run_id)
        if not run.recording_path and pending is None:
            raise HTTPException(status_code=404, detail="No recording to delete")

        recording_path = Path(_safe_path(CLIPS_DIR, run.recording_path)) if run.recording_path else pending["canonical"]
        canonical = pending["canonical"] if pending else recording_path
        if run.capture_source and run.capture_source.lower().endswith(".mp4"):
            canonical = Path(_safe_path(CLIPS_DIR, run.capture_source))
        if canonical.parent != recording_path.parent or (pending and canonical != pending["canonical"]):
            raise HTTPException(status_code=409, detail="Recording ownership does not match its capture folder")
        with _engine_lock:
            engine = _engine
            with engine._recording_lock if engine else nullcontext():
                with engine._p2_active_lock if engine else nullcontext():
                    source_key = os.path.normcase(os.path.abspath(canonical))
                    if engine:
                        if any(Path(source).parent == canonical.parent for source in engine._p1_processing):
                            raise HTTPException(status_code=409, detail="Recording stats are being processed")
                        if any(source == source_key for source, _identifier in engine._p2_processing):
                            raise HTTPException(status_code=409, detail="Recording is being processed")
                        if engine._recording_path and Path(engine._recording_path).parent == canonical.parent:
                            raise HTTPException(status_code=409, detail="Recording is still active")
                    if pending:
                        if run.recording_path and recording_path.exists():
                            raise HTTPException(status_code=409, detail="An interrupted deletion needs recovery; original recording retained")
                        if Path(str(canonical.with_name(canonical.stem + "_audio.wav")) + ".recording").exists():
                            raise HTTPException(status_code=409, detail="Game audio is still finishing")
                        if run.recording_path:
                            run.recording_path = None
                            db.commit()
                        deletion = _cleanup_recording_deletion(pending)
                    else:
                        paths = _full_recording_files(canonical, recording_path)
                        # A locked file or failed commit restores every file already moved.
                        with _staged_recording_deletion(paths, canonical.parent, run_id=run_id,
                                                        canonical=canonical) as deletion:
                            run.recording_path = None
                            db.commit()
                    if engine:
                        engine._dismissed_files.add(canonical.name)
                        engine._p2_waiting = [(f, r) for f, r in engine._p2_waiting if r != run_id]
                        engine._p2_held = [(f, r) for f, r in engine._p2_held if r != run_id]
            if engine:
                engine.remove_processing_item(canonical.name)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    invalidate_clips_cache()
    return JSONResponse(content={"run_id": run_id, **deletion})


def _load_pending_recording_deletion(run_id: int) -> dict | None:
    """Read only the exact retry ticket for this run, never sweep staging folders."""
    root = Path(CLIPS_DIR).resolve()
    ticket = root / f".runlog-delete-{run_id}.json"
    if not ticket.exists():
        return None
    try:
        if ticket.is_symlink() or ticket.resolve().parent != root or ticket.stat().st_size > 262144:
            raise ValueError("Invalid deletion ticket")
        metadata = json.loads(ticket.read_text(encoding="utf-8"))
        if (not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int or
                metadata["schema_version"] != 1 or type(metadata.get("run_id")) is not int or
                metadata["run_id"] != run_id):
            raise ValueError("Deletion ticket does not match this run")
        for field in ("canonical", "staging"):
            value = metadata.get(field)
            if (not isinstance(value, str) or not value or Path(value).is_absolute() or
                    Path(value).drive or ".." in Path(value).parts):
                raise ValueError("Invalid deletion ticket path")
        canonical = Path(_safe_path(str(root), metadata["canonical"]))
        raw_staging = root / metadata["staging"]
        staging = raw_staging.resolve()
        if (canonical.suffix.lower() != ".mp4" or staging.parent != canonical.parent or
                not re.fullmatch(r"\.runlog-delete-[a-z0-9_]{8}", staging.name) or
                os.path.normcase(str(raw_staging.absolute())) != os.path.normcase(str(staging))):
            raise ValueError("Invalid owned staging directory")
        names = metadata.get("files")
        if not isinstance(names, list) or len(names) > 2048:
            raise ValueError("Invalid deletion ticket files")
        stem = re.escape(canonical.stem)
        video_stem = stem + r"(?:_(?:part_\d+|complete(?:_\d+)?))?"
        media = re.compile(video_stem + r"(?:\.mp4(?:\.(?:events|endgame))?|_(?:thumb\.jpg|sprite\.(?:jpg|json)))$", re.IGNORECASE)
        exact = {canonical.name + suffix for suffix in (".segments.json", ".p1done", ".p2done", ".encoded", ".audio-recovery.json")}
        wave_name = canonical.stem + "_audio.wav"
        exact.update(wave_name + suffix for suffix in ("", ".timing.json", ".recovery.json"))
        exact = {name.casefold() for name in exact}
        if any(not isinstance(name, str) or not name or Path(name).name != name or "/" in name or "\\" in name
               or not (media.fullmatch(name) or name.casefold() in exact) for name in names):
            raise ValueError("Deletion ticket includes unowned files")
        if len({os.path.normcase(name) for name in names}) != len(names):
            raise ValueError("Deletion ticket repeats a file")
        if staging.exists():
            if not staging.is_dir() or any(child.name not in names or child.is_symlink() or
                                          child.resolve().parent != staging or not child.is_file()
                                          for child in staging.iterdir()):
                raise ValueError("Staging contains files not owned by this deletion")
        return {"ticket": ticket, "canonical": canonical, "staging": staging,
                "files": [staging / name for name in names]}
    except (OSError, ValueError, TypeError, KeyError, HTTPException) as error:
        raise HTTPException(status_code=409, detail="Pending recording deletion metadata could not be verified") from error


def _cleanup_recording_deletion(pending: dict) -> dict:
    try:
        for path in pending["files"]:
            if path.exists():
                path.unlink()
        if pending["staging"].exists():
            pending["staging"].rmdir()
        pending["ticket"].unlink(missing_ok=True)
        return {"status": "deleted"}
    except OSError:
        return {"status": "cleanup_pending", "retryable": True,
                "warning": "Some recording files are still on disk. Close playback or make the files writable, then retry deletion."}


@contextmanager
def _staged_recording_deletion(paths: set[Path], folder: Path, *, run_id: int | None = None,
                               canonical: Path | None = None):
    """Make deletion reversible until the database change commits."""
    # Reject routine Windows readonly failures before moving even the first file.
    for path in paths:
        if path.exists() and getattr(path.stat(), "st_file_attributes", 0) & 1:
            raise HTTPException(status_code=409, detail="Recording files are read-only; make them writable before deleting")
    staging = Path(tempfile.mkdtemp(prefix=".runlog-delete-", dir=folder))
    moved = []
    ticket = None
    pending = None
    deletion = {"status": "deleted"}
    try:
        for path in sorted(paths):
            if not path.exists():
                continue
            if not path.is_file():
                raise OSError("A recording asset is not a regular file")
            destination = staging / path.name
            path.replace(destination)
            moved.append((path, destination))
        if run_id is not None:
            root = Path(CLIPS_DIR).resolve()
            if canonical is None or canonical.resolve().parent != staging.parent.resolve():
                raise ValueError("Deletion ownership does not match its staging folder")
            destination = root / f".runlog-delete-{run_id}.json"
            if destination.exists():
                raise HTTPException(status_code=409, detail="A previous deletion still needs cleanup")
            metadata = {"schema_version": 1, "run_id": run_id,
                        "canonical": canonical.resolve().relative_to(root).as_posix(),
                        "staging": staging.resolve().relative_to(root).as_posix(),
                        "files": [path.name for _original, path in moved]}
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root,
                                                  prefix=".runlog-delete-ticket-", suffix=".tmp", delete=False) as stream:
                    temporary = Path(stream.name)
                    json.dump(metadata, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(destination)
                ticket = destination
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            # Verify ownership and bounds before the caller commits its DB row.
            pending = _load_pending_recording_deletion(run_id)
        yield deletion
    except BaseException as error:
        restore_errors = []
        for original, staged in reversed(moved):
            try:
                staged.replace(original)
            except OSError as restore_error:
                restore_errors.append(restore_error)
        if restore_errors:
            raise HTTPException(status_code=500, detail="Recording deletion failed; recoverable files were retained in its capture folder") from error
        if ticket is not None:
            ticket.unlink(missing_ok=True)
        staging.rmdir()
        if isinstance(error, OSError):
            raise HTTPException(status_code=409, detail="Recording files are busy; close playback and retry") from error
        raise
    else:
        if ticket is not None:
            deletion.update(_cleanup_recording_deletion(pending))
        else:
            try:
                for _original, staged in moved:
                    staged.unlink()
                staging.rmdir()
            except OSError:
                deletion.update(status="cleanup_pending", retryable=True,
                                warning="Some recording files remain in the capture folder")


def _full_recording_files(canonical: Path, review: Path) -> set[Path]:
    folder = canonical.parent.resolve()
    pattern = re.compile(re.escape(canonical.stem) + r"_(?:part_\d+|complete(?:_\d+)?)\.mp4$")
    videos = {canonical.resolve(), review.resolve()}
    if folder.is_dir():
        videos.update(path.resolve() for path in folder.iterdir() if pattern.fullmatch(path.name))
    manifest = Path(str(canonical) + ".segments.json")
    if manifest.is_file():
        try:
            if manifest.stat().st_size > 262144:
                raise ValueError("Recording manifest exceeds its size limit")
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or not isinstance(metadata.get("segments", []), list):
                raise ValueError("Recording manifest must contain an object and segment list")
            names = [part["path"] for part in metadata.get("segments", [])]
            if metadata.get("joined_path"):
                names.append(metadata["joined_path"])
            for name in names:
                if not isinstance(name, str) or Path(name).name != name or "/" in name or "\\" in name:
                    raise ValueError("Invalid capture media filename")
                candidate = (folder / name).resolve()
                if candidate.parent != folder or not (candidate.name == canonical.name or pattern.fullmatch(candidate.name)):
                    raise ValueError("Invalid capture media reference")
                videos.add(candidate)
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise HTTPException(status_code=409, detail="Recording recovery metadata could not be verified") from error
    if any(path.parent != folder or path.suffix.lower() != ".mp4"
           or not (path.name == canonical.name or pattern.fullmatch(path.name)) for path in videos):
        raise HTTPException(status_code=400, detail="Invalid recording media path")
    wave_path = canonical.with_name(canonical.stem + "_audio.wav")
    if Path(str(wave_path) + ".recording").exists():
        raise HTTPException(status_code=409, detail="Game audio is still finishing")
    paths = set(videos)
    for video in videos:
        for suffix in ("_thumb.jpg", "_sprite.jpg", "_sprite.json"):
            paths.add(video.with_name(video.stem + suffix))
        for suffix in (".events", ".endgame"):
            paths.add(Path(str(video) + suffix))
    paths.update((wave_path, Path(str(wave_path) + ".timing.json"), Path(str(wave_path) + ".recovery.json"), manifest,
                  Path(str(canonical) + ".p1done"), Path(str(canonical) + ".p2done"),
                  Path(str(canonical) + ".encoded"), Path(str(canonical) + ".audio-recovery.json")))
    return paths


class ClipCutRequest(BaseModel):
    source: str
    in_point: float
    out_point: float
    name: str = "custom"


@router.post("/clip/cut")
def cut_custom_clip(body: ClipCutRequest):
    """Create a custom clip from a video using IN/OUT points. Stream copy, no re-encode."""
    import re

    if body.in_point < 0:
        raise HTTPException(status_code=400, detail="IN point must be >= 0")
    if body.out_point <= body.in_point:
        raise HTTPException(status_code=400, detail="OUT point must be after IN point")
    if body.out_point > 86400:
        raise HTTPException(status_code=400, detail="OUT point exceeds maximum (24h)")
    duration = body.out_point - body.in_point
    if duration < 1.0:
        raise HTTPException(status_code=400, detail="Clip must be at least 1 second")

    source_path = _safe_path(CLIPS_DIR, body.source)
    if not os.path.exists(source_path):
        raise HTTPException(status_code=404, detail="Source video not found")

    source_dir = os.path.dirname(source_path)
    source_name = os.path.basename(body.source)

    # Extract run timestamp from source filename or folder name
    ts_match = re.search(r'(\d{8}_\d{6})', source_name)
    if not ts_match:
        folder_name = os.path.basename(source_dir)
        ts_match = re.search(r'(\d{8}_\d{6})', folder_name)
    from datetime import datetime
    tag = ts_match.group(1) if ts_match else datetime.now().strftime('%Y%m%d_%H%M%S')

    # Sanitize name for filename
    safe_name = re.sub(r'[^a-z0-9_]', '', body.name.lower().replace(' ', '_').replace('-', '_'))
    if not safe_name:
        safe_name = "custom"

    # Avoid filename collisions
    idx = 1
    while True:
        filename = f"clip_{tag}_{safe_name}_{idx}.mp4"
        clip_path = os.path.join(source_dir, filename)
        if not os.path.exists(clip_path):
            break
        idx += 1

    # Stream copy cut
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', str(body.in_point),
        '-i', source_path,
        '-t', str(duration),
        '-map', '0:v:0', '-map', '0:a?', '-c', 'copy',
        '-movflags', '+faststart',
        clip_path,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise HTTPException(status_code=500, detail=f"ffmpeg failed: {result.stderr[:200]}")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="ffmpeg timed out")

    if not os.path.exists(clip_path) or os.path.getsize(clip_path) == 0:
        raise HTTPException(status_code=500, detail="Clip file is empty or missing")

    # Generate thumbnail at 50% of clip
    thumb_path = clip_path.replace(".mp4", "_thumb.jpg")
    mid = duration * 0.5
    try:
        subprocess.run(
            ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
             '-ss', str(mid), '-i', clip_path,
             '-vframes', '1', '-vf', 'scale=384:-1',
             '-q:v', '5', thumb_path],
            capture_output=True, timeout=15,
        )
    except Exception:
        pass

    # Generate sprite sheet
    from ..video_processor import _generate_sprite_sheet
    _generate_sprite_sheet(clip_path, duration)

    # Build serve path
    run_folder = os.path.basename(source_dir)
    serve_path = f"{run_folder}/{filename}"

    size_mb = os.path.getsize(clip_path) / (1024 * 1024)
    print(f"[clip/cut] Custom clip: {filename} ({duration:.1f}s, {size_mb:.1f}MB)")
    invalidate_clips_cache()

    return JSONResponse(content={
        "status": "created",
        "filename": serve_path,
        "duration": round(duration, 1),
        "name": body.name,
    })
