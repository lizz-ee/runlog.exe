import json
import os
import subprocess
import tempfile
import re
import threading
from copy import deepcopy

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import _DATA_DIR, _STORAGE_DIR, _SETTINGS_FILE, settings
from .. import ai_client

router = APIRouter()
_settings_lock = threading.RLock()
_storage_migration_lock = threading.Lock()


class _SettingsSnapshot(dict):
    def __init__(self, values):
        super().__init__(values)
        self.original = deepcopy(values)


def _load_settings() -> dict:
    with _settings_lock:
        if os.path.exists(_SETTINGS_FILE):
            try:
                with open(_SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return _SettingsSnapshot(data if isinstance(data, dict) else {})
            except (json.JSONDecodeError, OSError) as e:
                print(f"[settings] Could not read settings file: {e}")
        return _SettingsSnapshot({})


def _save_settings(data: dict) -> None:
    with _settings_lock:
        values = dict(data)
        if isinstance(data, _SettingsSnapshot):
            values = dict(_load_settings())
            for key in data.original.keys() - data.keys():
                values.pop(key, None)
            for key, value in data.items():
                if key not in data.original or value != data.original[key]:
                    values[key] = value
        directory = os.path.dirname(_SETTINGS_FILE)
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix="settings_", suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(values, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, _SETTINGS_FILE)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)


class ApiKeyUpdate(BaseModel):
    api_key: str


class ConfigUpdate(BaseModel):
    key: str
    value: str | int | float | bool


# Defaults for all configurable settings
DEFAULTS = {
    "encoder": "hevc",
    "bitrate": 20,         # Mbps — 1440p30 HEVC is visually ~transparent at 20; cuts live disk write + post-run decode vs the old 50
    "fps": 30,             # 30 is plenty for an OCR + clip-review tool and halves every per-frame in-game + post-run cost; opt back to 60 in SYS.CONFIG
    "resolution": "1440p",  # native | 1440p | 1080p | 720p — 1440p cuts the shared-engine BGRA→NV12 convert/scale + NVENC load vs native 4K
    "audio_capture": True,  # Sidecar loopback audio capture for Alpha P2/clips
    "capture_mode": "video",  # video | stats
    "resource_mode": "balanced",  # balanced | low
    "low_decode_adapter": "windows",  # windows | integrated (LOW background video analysis)
    "player_gamertag": "",
    "p1_workers": 4,
    "p2_workers": 1,
    "auto_p1": True,       # Auto-run Phase 1 (stats extraction) when recording finishes
    "auto_p2": True,       # Auto-run Phase 2 (narrative + clips) when Phase 1 finishes
    "processing_guard_mode": "recording",  # recording | game | off
    "pause_processing_while_game_running": True,  # legacy compatibility key
    "hardware_acceleration": True,  # software compositing costs more CPU/RAM at 4K; opt out only for driver issues
    "processor_mode": "alpha",  # "alpha" (local), "hybrid" (local + Claude fallback), "claude" (API/CLI only)
    "cli_downscale_uploads": False,  # downscale CLI Phase-1 screenshots to 1568px before upload (opt-in; the API caps there anyway, but verify stat-read accuracy first)
    "auth_mode": "api",    # "api" or "cli"
    "model": "sonnet",     # "sonnet" or "haiku"
    "uplink_model": "haiku",  # "haiku" or "sonnet" for UPLINK chat/briefing
    "capture_model_id": "",
    "uplink_model_id": "",
}


def get_config_value(key: str):
    """Get a config value from settings.json, falling back to defaults."""
    saved = _load_settings()
    return saved.get(key, DEFAULTS.get(key))


@router.get("/")
def get_settings():
    """Get current settings. API key is masked for security."""
    saved = _load_settings()
    key = saved.get("anthropic_api_key", "") or settings.anthropic_api_key
    masked = ""
    if key:
        masked = key[:7] + "•••••" + key[-4:] if len(key) > 11 else "••••••••"

    cli_found = ai_client.find_cli() is not None

    return {
        "has_api_key": bool(key),
        "api_key_masked": masked,
        "api_key_source": "settings" if saved.get("anthropic_api_key") else ("env" if settings.anthropic_api_key else "none"),
        "cli_available": cli_found,
        # Config values
        "encoder": saved.get("encoder", DEFAULTS["encoder"]),
        "bitrate": saved.get("bitrate", DEFAULTS["bitrate"]),
        "fps": saved.get("fps", DEFAULTS["fps"]),
        "resolution": saved.get("resolution", DEFAULTS["resolution"]),
        "audio_capture": saved.get("audio_capture", DEFAULTS["audio_capture"]),
        "capture_mode": saved.get("capture_mode", DEFAULTS["capture_mode"]),
        "resource_mode": saved.get("resource_mode", DEFAULTS["resource_mode"]),
        "low_decode_adapter": saved.get("low_decode_adapter", DEFAULTS["low_decode_adapter"]),
        "player_gamertag": saved.get("player_gamertag", DEFAULTS["player_gamertag"]),
        "p1_workers": saved.get("p1_workers", DEFAULTS["p1_workers"]),
        "p2_workers": saved.get("p2_workers", DEFAULTS["p2_workers"]),
        "auto_p1": saved.get("auto_p1", DEFAULTS["auto_p1"]),
        "auto_p2": saved.get("auto_p2", DEFAULTS["auto_p2"]),
        "processing_guard_mode": saved.get("processing_guard_mode", DEFAULTS["processing_guard_mode"]),
        "pause_processing_while_game_running": saved.get("pause_processing_while_game_running", DEFAULTS["pause_processing_while_game_running"]),
        "hardware_acceleration": saved.get("hardware_acceleration", DEFAULTS["hardware_acceleration"]),
        "processor_mode": saved.get("processor_mode", DEFAULTS["processor_mode"]),
        "cli_downscale_uploads": saved.get("cli_downscale_uploads", DEFAULTS["cli_downscale_uploads"]),
        "auth_mode": saved.get("auth_mode", DEFAULTS["auth_mode"]),
        "model": saved.get("model", DEFAULTS["model"]),
        "uplink_model": saved.get("uplink_model", DEFAULTS["uplink_model"]),
        "capture_model_id": saved.get("capture_model_id", DEFAULTS["capture_model_id"]),
        "uplink_model_id": saved.get("uplink_model_id", DEFAULTS["uplink_model_id"]),
        # Storage
        "storage_path": saved.get("storage_path", ""),
        "storage_path_active": _STORAGE_DIR,
        "storage_path_default": _DATA_DIR,
    }


@router.post("/api-key")
def set_api_key(body: ApiKeyUpdate):
    """Save the Anthropic API key."""
    key = body.api_key.strip()
    if not key.startswith("sk-ant-"):
        raise HTTPException(status_code=400, detail="Invalid API key format. Key should start with 'sk-ant-'")

    saved = _load_settings()
    saved["anthropic_api_key"] = key
    _save_settings(saved)

    # Update the runtime config so it takes effect immediately
    settings.anthropic_api_key = key

    return {"status": "saved"}


@router.post("/api-key/test")
def test_api_key_endpoint(body: ApiKeyUpdate):
    """Test an API key by making a minimal API call."""
    from anthropic import AuthenticationError

    key = body.api_key.strip()
    try:
        return ai_client.test_api_key(key)
    except ValueError as e:
        print(f"[settings] API key validation error: {e}")
        raise HTTPException(status_code=400, detail="Invalid API key format")
    except AuthenticationError:
        raise HTTPException(status_code=401, detail="Invalid API key")
    except Exception as e:
        print(f"[settings] API key test failed: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Could not verify API key")


@router.delete("/api-key")
def remove_api_key():
    """Remove the saved API key."""
    saved = _load_settings()
    saved.pop("anthropic_api_key", None)
    _save_settings(saved)
    settings.anthropic_api_key = ""
    return {"status": "removed"}


@router.post("/config")
def update_config(body: ConfigUpdate):
    """Update a single config value."""
    allowed_keys = set(DEFAULTS.keys()) | {"storage_path"}
    if body.key not in allowed_keys:
        raise HTTPException(status_code=400, detail=f"Unknown config key: {body.key}")
    value = body.value
    if body.key in ("capture_model_id", "uplink_model_id"):
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="API model ID must be text")
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{0,119}", value):
            raise HTTPException(status_code=400, detail="Invalid API model ID")
    if body.key in ("model", "uplink_model") and value not in ("sonnet", "haiku"):
        raise HTTPException(status_code=400, detail=f"Invalid model: {value}. Must be 'sonnet' or 'haiku'")
    if body.key == "encoder" and value not in ("hevc", "h264"):
        raise HTTPException(status_code=400, detail=f"Invalid encoder: {value}. Must be 'hevc' or 'h264'")
    if body.key == "resolution" and value not in ("native", "1440p", "1080p", "720p"):
        raise HTTPException(status_code=400, detail=f"Invalid resolution: {value}. Must be 'native', '1440p', '1080p', or '720p'")
    if body.key == "processor_mode" and value not in ("alpha", "hybrid", "claude"):
        raise HTTPException(status_code=400, detail=f"Invalid processor_mode: {value}. Must be 'alpha', 'hybrid', or 'claude'")
    if body.key == "capture_mode" and value not in ("video", "stats"):
        raise HTTPException(status_code=400, detail="capture_mode must be video or stats")
    if body.key == "resource_mode" and value not in ("balanced", "low"):
        raise HTTPException(status_code=400, detail="resource_mode must be balanced or low")
    if body.key == "low_decode_adapter" and value not in ("windows", "integrated"):
        raise HTTPException(status_code=400, detail="low_decode_adapter must be windows or integrated")
    if body.key == "player_gamertag":
        if not isinstance(value, str) or len(value.strip()) > 100:
            raise HTTPException(status_code=400, detail="Player tag must be text up to 100 characters")
        value = value.strip()
    if body.key == "auth_mode" and value not in ("api", "cli"):
        raise HTTPException(status_code=400, detail=f"Invalid auth_mode: {value}. Must be 'api' or 'cli'")
    if body.key == "processing_guard_mode" and value not in ("recording", "game", "off"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid processing_guard_mode: {value}. Must be 'recording', 'game', or 'off'",
        )

    numeric_limits = {
        "bitrate": (10, 100),
        "fps": (30, 60),
        "p1_workers": (1, 8),
        "p2_workers": (1, 4),
    }
    if body.key in numeric_limits:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise HTTPException(status_code=400, detail=f"Invalid {body.key}: must be an integer")
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(status_code=400, detail=f"Invalid {body.key}: must be a number")
        min_value, max_value = numeric_limits[body.key]
        if value < min_value or value > max_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {body.key}: must be between {min_value} and {max_value}",
            )
        if body.key == "fps" and value not in (30, 60):
            raise HTTPException(status_code=400, detail="Invalid fps: must be 30 or 60")

    if body.key in ("audio_capture", "auto_p1", "auto_p2", "pause_processing_while_game_running", "hardware_acceleration", "cli_downscale_uploads") and not isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"Invalid {body.key}: must be true or false")

    # Special handling for storage_path — validate directory exists
    if body.key == "storage_path":
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="Invalid storage_path: must be a string")
        path = str(value).strip()
        if path:
            os.makedirs(path, exist_ok=True)
            if not os.path.isdir(path):
                raise HTTPException(status_code=400, detail=f"Cannot create directory: {path}")
            # Create subdirectories
            os.makedirs(os.path.join(path, "recordings"), exist_ok=True)
            os.makedirs(os.path.join(path, "clips"), exist_ok=True)
        value = path

    saved = _load_settings()
    saved[body.key] = value
    if body.key == "resource_mode" and value == "low":
        saved.update(p1_workers=1, p2_workers=1, processing_guard_mode="game")
    _save_settings(saved)

    # Capture engine settings that do not require recreating worker pools can
    # take effect immediately when the engine is already running.
    if body.key == "processing_guard_mode":
        try:
            from . import capture_api
            if capture_api._engine is not None:
                capture_api._engine.set_processing_guard_mode(str(value))
        except Exception:
            pass
    elif body.key == "pause_processing_while_game_running":
        try:
            from . import capture_api
            if capture_api._engine is not None:
                capture_api._engine.set_pause_processing_while_game_running(bool(value))
        except Exception:
            pass
    elif body.key == "resource_mode" and value == "low":
        from . import capture_api
        if capture_api._engine is not None:
            capture_api._engine.set_processing_guard_mode("game")

    # The recorder's WGC capture rate cap is set at process startup from the
    # fps env var, so an fps change has to bounce the recorder to take effect.
    # Skip the bounce while a recording is in progress — would cut the run.
    # Instead flag a deferred restart that the capture engine performs in
    # _stop_recording() once the in-flight run is finalized.
    note = None
    if body.key in ("fps", "capture_mode"):
        try:
            from . import capture_api
            engine = capture_api._engine
            if engine is not None and engine._recorder.is_running:
                if engine._recording or engine._recorder.recording:
                    engine._recorder.fps_restart_pending = True
                    note = "Capture settings saved. The recorder will restart after the current capture finishes."
                else:
                    engine.restart_recorder()
        except Exception as e:
            print(f"[settings] Recorder restart on fps change failed: {e}")
    elif body.key == "storage_path":
        note = "Restart the app for storage_path changes to take effect."
    elif body.key == "hardware_acceleration":
        note = "New video scans use this setting immediately. Restart RunLog to apply it to the dashboard."
    elif body.key in ("resource_mode", "p1_workers", "p2_workers"):
        note = "Worker limits apply after restarting detection or the app."

    return {"status": "saved", "key": body.key, "value": value, "note": note}


@router.get("/browse-folder")
def browse_folder():
    """Open a native Windows folder picker dialog and return the selected path."""
    import threading

    result = {"path": None}

    def _pick():
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title="Select storage folder")
        root.destroy()
        if path:
            result["path"] = os.path.normpath(path)

    # tkinter must run on its own thread to avoid blocking the event loop
    t = threading.Thread(target=_pick)
    t.start()
    t.join(timeout=120)

    if result["path"]:
        return {"path": result["path"]}
    return {"path": None}


class MigrateStorageRequest(BaseModel):
    new_path: str


def _copy_storage_tree(source, destination):
    """Resume identical copies while refusing to overwrite unrelated destination files."""
    import filecmp
    import shutil
    from pathlib import Path

    source, destination = Path(source), Path(destination)
    for directory, folders, files in os.walk(source):
        for name in folders + files:
            item = Path(directory) / name
            target = destination / item.relative_to(source)
            if item.is_symlink() or target.is_symlink():
                raise OSError("Storage migration does not follow symbolic links")

    def copy_file(src, dst):
        if os.path.exists(dst):
            if not filecmp.cmp(src, dst, shallow=False):
                raise FileExistsError(f"Destination already contains a different file: {dst}")
            return dst
        return shutil.copy2(src, dst)

    shutil.copytree(source, destination, dirs_exist_ok=True, copy_function=copy_file)


@router.post("/migrate-storage")
def migrate_storage(body: MigrateStorageRequest):
    """Copy media safely and publish paths only after every source was copied."""
    from contextlib import nullcontext
    from pathlib import Path
    from ..database import SessionLocal
    from ..models import Run, SpawnPoint, Loadout
    from . import capture_api

    if not body.new_path.strip():
        raise HTTPException(status_code=400, detail="new_path is required")
    target = Path(body.new_path).expanduser().resolve()
    active = Path(_STORAGE_DIR).resolve()
    if target == active:
        return {"status": "unchanged", "moved_runs": 0, "moved_recordings": 0, "db_paths_updated": 0, "errors": None}
    sources = list(dict.fromkeys((Path(_DATA_DIR).resolve(), active)))
    for source in sources:
        for category in ("clips", "recordings"):
            old, new = source / category, target / category
            if old.is_relative_to(new) or new.is_relative_to(old):
                raise HTTPException(status_code=400, detail="Source and destination media folders must not overlap")
    capture_engine = capture_api._engine
    engine_lock = capture_engine._recording_lock if capture_engine is not None else nullcontext()
    with _storage_migration_lock, engine_lock:
        was_running = bool(capture_engine and capture_engine._running)
        if capture_engine is not None:
            statuses = {item["status"] for item in capture_engine.get_status().get("processing_items", [])}
            busy = statuses.intersection({"extracting_frames", "analyzing_stats", "saving", "analyzing_gameplay", "cutting_clips"})
            if capture_engine._recording or capture_engine._p2_active or busy or capture_engine._asset_generating:
                raise HTTPException(status_code=409, detail="Finish the current recording and processing jobs before migrating storage")
            if was_running:
                capture_engine.stop()
                # A worker may have been submitted just before the idle check.
                # Drain that transition before copying files it could still write.
                for executor in (capture_engine._p1_executor, capture_engine._p2_executor):
                    if executor is not None:
                        executor.shutdown(wait=True, cancel_futures=True)
        try:
            mappings = []
            copied_runs = copied_recordings = 0
            for source in sources:
                for category in ("clips", "recordings"):
                    old, new = source / category, target / category
                    new.mkdir(parents=True, exist_ok=True)
                    if not old.is_dir():
                        continue
                    _copy_storage_tree(old, new)
                    mappings.append((old, new))
                    if category == "clips":
                        copied_runs += sum(item.is_dir() for item in old.iterdir())
                    else:
                        copied_recordings += sum(item.is_file() for item in old.iterdir())

            def rebase(value):
                if not value:
                    return value
                path = Path(value).resolve()
                for old, new in mappings:
                    if path.is_relative_to(old):
                        destination = new / path.relative_to(old)
                        if destination.exists():
                            return str(destination)
                return value

            updated = 0
            with _settings_lock, SessionLocal() as db:
                before = _load_settings()
                saved = _load_settings()
                saved["storage_path"] = str(target)
                try:
                    for run in db.query(Run).all():
                        changed = False
                        for field in ("recording_path", "capture_source", "screenshot_path"):
                            original = getattr(run, field)
                            replacement = rebase(original)
                            if original != replacement:
                                setattr(run, field, replacement)
                                changed = True
                        evidence = deepcopy(run.field_evidence or {})
                        for item in evidence.values():
                            if isinstance(item, dict) and item.get("image_path"):
                                original = item["image_path"]
                                item["image_path"] = rebase(original)
                                changed = changed or item["image_path"] != original
                        if changed:
                            run.field_evidence = evidence
                            updated += 1
                    for model in (SpawnPoint, Loadout):
                        for row in db.query(model).filter(model.screenshot_path.isnot(None)).all():
                            row.screenshot_path = rebase(row.screenshot_path)
                    db.flush()
                    _save_settings(saved)
                    db.commit()
                except Exception:
                    db.rollback()
                    # File publication and the DB commit are separate resources.
                    # Restore the previous setting before reporting a failure.
                    _save_settings(dict(before))
                    raise
        except Exception as error:
            if was_running:
                capture_engine.start()
            raise HTTPException(status_code=500, detail=f"Migration incomplete. Original media and paths retained. {error}")
        return {
            "status": "migrated", "moved_runs": copied_runs,
            "moved_recordings": copied_recordings, "db_paths_updated": updated,
            "errors": None,
            "note": "Restart the app to use the new storage folder. Original media is retained for recovery.",
        }


@router.get("/cli-status")
def check_cli_status():
    """Check if Claude CLI is installed and actually authenticated."""
    return ai_client.cli_status()


@router.post("/cli-login")
def cli_login_endpoint():
    """Launch `claude auth login` to open browser for OAuth."""
    try:
        return ai_client.cli_login()
    except RuntimeError as e:
        print(f"[settings] CLI login failed: {e}")
        raise HTTPException(status_code=404, detail="Claude CLI not found")


@router.post("/cli-logout")
def cli_logout_endpoint():
    """Log out of Claude CLI."""
    try:
        return ai_client.cli_logout()
    except RuntimeError as e:
        print(f"[settings] CLI logout failed: {e}")
        raise HTTPException(status_code=500, detail="Logout failed")


@router.post("/cli-update")
def cli_update_endpoint():
    """Update Claude CLI to latest version via npm."""
    try:
        return ai_client.cli_update()
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Update timed out")
    except RuntimeError as e:
        print(f"[settings] CLI update RuntimeError: {e}")
        raise HTTPException(status_code=500, detail="CLI update failed")
    except Exception as e:
        print(f"[settings] CLI update error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="CLI update failed")


@router.get("/cli-latest-version")
def cli_latest_version_endpoint():
    """Check the latest published version of Claude CLI from npm."""
    latest = ai_client.cli_latest_version()
    return {"latest": latest, "available": latest is not None}
