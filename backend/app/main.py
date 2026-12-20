from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from sqlalchemy import func, inspect, text
import os
import threading
import math
from datetime import datetime, timezone

from .database import engine, Base, backup_sqlite_database
from .api import api_router
from .config import settings, _DATA_DIR
from .security import AUTH_PROTOCOL, LoopbackAuthMiddleware

DATABASE_SCHEMA_VERSION = 1


def _restore_legacy_spawn_links(db):
    from .api.spawns import link_run_to_spawn
    from .models import Run, SpawnPoint

    # Older spawn uploads recorded only the originating run on the marker.
    # More than one such marker leaves the intended assignment ambiguous.
    single_upload = db.query(
        SpawnPoint.run_id, func.min(SpawnPoint.id).label("spawn_id"),
    ).filter(SpawnPoint.run_id.isnot(None)).group_by(SpawnPoint.run_id).having(func.count() == 1).subquery()
    candidates = db.query(Run, SpawnPoint).select_from(Run).join(
        single_upload, single_upload.c.run_id == Run.id,
    ).join(SpawnPoint, SpawnPoint.id == single_upload.c.spawn_id).filter(Run.spawn_point_id.is_(None))
    for run, spawn in candidates:
        overrides = run.field_overrides or {}
        if "spawn_point_id" in overrides or (not run.map_name and "map_name" in overrides):
            continue
        if run.map_name and run.map_name.casefold() != spawn.map_name.casefold():
            continue
        link_run_to_spawn(run, spawn)
    db.commit()


def initialize_database():
    """Back up, migrate, and seed data only when application startup is requested."""
    from .config import initialize_storage
    initialize_storage()
    # Auto-backup DB on startup (keep last 7 backups)
    _db_file = engine.url.database if engine.dialect.name == "sqlite" else None
    _backup_dir = os.path.join(_DATA_DIR, "backups")
    if _db_file:
        _backup = backup_sqlite_database(_db_file, _backup_dir)
        if _backup:
            print(f"[backup] Saved {os.path.basename(_backup)}")

    # Schema changes are additive and share one transaction with the version.
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            version = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
            if version > DATABASE_SCHEMA_VERSION:
                raise RuntimeError("This database requires a newer version of RunLog")
        Base.metadata.create_all(bind=conn)
        inspector = inspect(conn)
        existing_cols = {c["name"] for c in inspector.get_columns("runs")}
        _migrations = {
            "grade": "ALTER TABLE runs ADD COLUMN grade VARCHAR(2)",
            "summary": "ALTER TABLE runs ADD COLUMN summary TEXT",
            "player_gamertag": "ALTER TABLE runs ADD COLUMN player_gamertag VARCHAR(100)",
            "viewed": "ALTER TABLE runs ADD COLUMN viewed BOOLEAN DEFAULT 0",
            "is_favorite": "ALTER TABLE runs ADD COLUMN is_favorite BOOLEAN DEFAULT 0",
            "starting_loadout_value": "ALTER TABLE runs ADD COLUMN starting_loadout_value FLOAT",
            "player_level": "ALTER TABLE runs ADD COLUMN player_level INTEGER",
            "vault_value": "ALTER TABLE runs ADD COLUMN vault_value FLOAT",
            "killed_by_weapon": "ALTER TABLE runs ADD COLUMN killed_by_weapon VARCHAR(100)",
            "damage_contributors": "ALTER TABLE runs ADD COLUMN damage_contributors JSON",
            "is_ranked": "ALTER TABLE runs ADD COLUMN is_ranked BOOLEAN DEFAULT 0",
            "map_variant": "ALTER TABLE runs ADD COLUMN map_variant VARCHAR(20)",
            "game_id": "ALTER TABLE runs ADD COLUMN game_id VARCHAR(100) NOT NULL DEFAULT 'marathon'",
            "profile_version": "ALTER TABLE runs ADD COLUMN profile_version VARCHAR(100)",
            "capture_mode": "ALTER TABLE runs ADD COLUMN capture_mode VARCHAR(20) NOT NULL DEFAULT 'video'",
            "capture_source": "ALTER TABLE runs ADD COLUMN capture_source VARCHAR(1000)",
            "field_evidence": "ALTER TABLE runs ADD COLUMN field_evidence JSON",
            "field_overrides": "ALTER TABLE runs ADD COLUMN field_overrides JSON",
            "needs_review": "ALTER TABLE runs ADD COLUMN needs_review BOOLEAN NOT NULL DEFAULT 0",
        }
        applied = 0
        for col_name, ddl in _migrations.items():
            if col_name not in existing_cols:
                conn.execute(text(ddl))
                applied += 1
        if applied:
            print(f"[migrate] Applied {applied} column migrations")

        # Create indexes on existing tables (idempotent — IF NOT EXISTS)
        _indexes = [
            "CREATE INDEX IF NOT EXISTS ix_runs_date ON runs (date)",
            "CREATE INDEX IF NOT EXISTS ix_runs_map_name ON runs (map_name)",
            "CREATE INDEX IF NOT EXISTS ix_runs_survived ON runs (survived)",
            "CREATE INDEX IF NOT EXISTS ix_runs_runner_id ON runs (runner_id)",
            "CREATE INDEX IF NOT EXISTS ix_runs_session_id ON runs (session_id)",
            "CREATE INDEX IF NOT EXISTS ix_runs_spawn_point_id ON runs (spawn_point_id)",
            "CREATE INDEX IF NOT EXISTS ix_runs_grade ON runs (grade)",
            "CREATE INDEX IF NOT EXISTS ix_runs_viewed ON runs (viewed)",
            "CREATE INDEX IF NOT EXISTS ix_runs_is_favorite ON runs (is_favorite)",
            "CREATE INDEX IF NOT EXISTS ix_runs_is_ranked ON runs (is_ranked)",
            "CREATE INDEX IF NOT EXISTS ix_runs_map_variant ON runs (map_variant)",
            "CREATE INDEX IF NOT EXISTS ix_runs_game_id ON runs (game_id)",
            "CREATE INDEX IF NOT EXISTS ix_runs_needs_review ON runs (needs_review)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_runs_capture_source ON runs (capture_source)",
            "CREATE INDEX IF NOT EXISTS ix_runs_map_date ON runs (map_name, date)",
            "CREATE INDEX IF NOT EXISTS ix_runs_session_date ON runs (session_id, date)",
        ]
        idx_applied = 0
        for ddl in _indexes:
            conn.execute(text(ddl))
            idx_applied += 1
        if idx_applied:
            print(f"[migrate] Ensured {idx_applied} indexes exist")
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql(f"PRAGMA user_version={DATABASE_SCHEMA_VERSION}")

    from .database import SessionLocal
    from .models import SpawnPoint
    _seed_db = SessionLocal()
    try:
        # Remove only unused obsolete reference rows. User-placed/custom spawns and
        # any rows already linked to a run are retained.
        from .models import Run
        _orphan_ids = [
            sid for (sid,) in _seed_db.query(SpawnPoint.id).filter(
                SpawnPoint.map_name == "Perimeter",
                SpawnPoint.spawn_location.in_(("Columns", "Tunnels")),
                SpawnPoint.game_coord_x.is_(None), SpawnPoint.game_coord_y.is_(None),
                SpawnPoint.x.is_(None), SpawnPoint.y.is_(None),
                SpawnPoint.notes.is_(None), SpawnPoint.screenshot_path.is_(None),
                SpawnPoint.run_id.is_(None), ~SpawnPoint.runs.any(),
            ).all()
        ]
        if _orphan_ids:
            _seed_db.query(Run).filter(Run.spawn_point_id.in_(_orphan_ids)).update(
                {Run.spawn_point_id: None}, synchronize_session=False
            )
            deleted = _seed_db.query(SpawnPoint).filter(SpawnPoint.id.in_(_orphan_ids)).delete(
                synchronize_session=False
            )
            _seed_db.commit()
            print(f"[seed] Removed {deleted} spawn point(s) without game coordinates")

        # Idempotent dupe consolidation: Outpost/Processing SE was the same
        # physical spawn as Processing E (same screen pos, game coords <1 unit
        # apart). The reference data dropped Processing SE in favour of the
        # recovered "Processing E" name. Migrate any runs pointing at the old
        # row to the surviving Processing E row, then delete the dupe.
        _dupe = _seed_db.query(SpawnPoint).filter_by(
            map_name="Outpost", spawn_location="Processing SE"
        ).order_by(SpawnPoint.id).first()
        if _dupe and not _dupe.notes and not _dupe.screenshot_path and _dupe.run_id is None:
            _keep = _seed_db.query(SpawnPoint).filter_by(
                map_name="Outpost", spawn_location="Processing E"
            ).order_by(SpawnPoint.id).first()
            if _keep and None not in (_dupe.game_coord_x, _dupe.game_coord_y, _keep.game_coord_x, _keep.game_coord_y) and math.hypot(
                _dupe.game_coord_x - _keep.game_coord_x, _dupe.game_coord_y - _keep.game_coord_y
            ) <= 1:
                _seed_db.query(Run).filter(Run.spawn_point_id == _dupe.id).update(
                    {Run.spawn_point_id: _keep.id}, synchronize_session=False
                )
                _seed_db.delete(_dupe)
                _seed_db.commit()
                print("[seed] Consolidated duplicate spawn point Outpost/Processing SE -> Processing E")
            elif _keep is None:
                # Surviving row not present yet; rename the dupe in-place so we
                # don't lose the data, and let the upsert below skip it.
                _dupe.spawn_location = "Processing E"
                _seed_db.commit()
                print("[seed] Renamed Outpost/Processing SE -> Processing E (no existing duplicate)")

        # World coordinates identify shipped markers after a user renames or
        # drags one. The name also recognizes older seeds without coordinates.
        _seed_file = os.path.join(os.path.dirname(__file__), "data", "spawn_points.json")
        if os.path.exists(_seed_file):
            import json
            with open(_seed_file) as f:
                _ref_spawns = json.load(f)
            existing = _seed_db.query(SpawnPoint.map_name, SpawnPoint.spawn_location,
                                      SpawnPoint.game_coord_x, SpawnPoint.game_coord_y).all()
            existing_keys = {(m, name) for m, name, _, _ in existing}
            existing_coords = {(m, x, y) for m, _, x, y in existing if x is not None and y is not None}
            added = 0
            for s in _ref_spawns:
                coords = (s["map_name"], s.get("game_coord_x"), s.get("game_coord_y"))
                if (s["map_name"], s["spawn_location"]) in existing_keys or coords in existing_coords:
                    continue
                _seed_db.add(SpawnPoint(
                    map_name=s["map_name"],
                    spawn_location=s["spawn_location"],
                    x=s.get("x"),
                    y=s.get("y"),
                    game_coord_x=s.get("game_coord_x"),
                    game_coord_y=s.get("game_coord_y"),
                ))
                added += 1
            if added:
                _seed_db.commit()
                print(f"[seed] Added {added} new spawn point(s) from updated reference data")
        _restore_legacy_spawn_links(_seed_db)
    finally:
        _seed_db.close()


# Session tracking — created on first run, not on startup (Option B)
# This avoids empty sessions from app open/close without playing
current_session_id = None  # Set when first run is processed
_session_lock = threading.Lock()

def get_or_create_session() -> int:
    """Get current session ID, creating one if needed."""
    global current_session_id
    from .database import SessionLocal
    with _session_lock:
        if current_session_id is not None:
            return current_session_id
        from .models import Session as SessionModel
        with SessionLocal() as db:
            session = SessionModel(started_at=datetime.now(timezone.utc))
            db.add(session)
            db.commit()
            current_session_id = session.id
        print(f"[session] Created session #{current_session_id}")
        return current_session_id

@asynccontextmanager
async def lifespan(application: FastAPI):
    initialize_database()
    from .api import capture_api
    capture_api.ensure_engine_started()
    try:
        yield
    finally:
        capture_api.shutdown_engine()


app = FastAPI(
    lifespan=lifespan,
    title="Marathon RunLog",
    description="Track your Marathon extraction runs with screenshot parsing",
    version="1.0.0",
)

_api_port = os.environ.get("RUNLOG_PORT", "8000")
_api_token = os.environ.get("RUNLOG_API_TOKEN", "")
_allowed_origins = ["http://localhost:5173", "http://localhost:3000", f"http://127.0.0.1:{_api_port}", "app://.", "file://"]
app.add_middleware(LoopbackAuthMiddleware, token=_api_token, allowed_origins=_allowed_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-Runlog-Token"],
)

app.include_router(api_router)


@app.get("/")
def root():
    return {"app": "Marathon RunLog", "version": "1.0.0", "status": "running",
            "auth_protocol": AUTH_PROTOCOL, "api_auth_required": bool(_api_token), "backend_pid": os.getpid()}
