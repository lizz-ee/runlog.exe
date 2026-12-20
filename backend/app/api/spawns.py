import json
import os
import uuid
import time as _time
from datetime import datetime, timezone

from typing import Optional

from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from sqlalchemy.orm import Session as DBSession
from PIL import Image
import io

from pydantic import BaseModel, Field

from sqlalchemy import func
from sqlalchemy.orm import joinedload
from ..database import get_db
from ..models import SpawnPoint, Run
from ..config import settings
from ..run_evidence import apply_run_corrections
from ..schemas import SpawnPointCreate, SpawnPointOut, ParsedSpawnScreenshot
from .screenshot import _call_claude, _extract_json

router = APIRouter()

# Simple TTL cache for heatmap — invalidated on spawn/run changes
_heatmap_cache: dict = {"data": None, "ts": 0}
_HEATMAP_TTL = 10  # seconds


def invalidate_heatmap_cache():
    """Call after any spawn or run mutation to bust the cache."""
    _heatmap_cache["data"] = None
    _heatmap_cache["ts"] = 0

SPAWN_PARSE_PROMPT = """Analyze this Marathon (Bungie 2026 extraction shooter) in-game screenshot taken at the start of a run when the player first spawns in.

I need you to identify the spawn location. Look for:
- The map name (shown on the HUD, loading screen, or identifiable from environment)
- The specific spawn location/area name (if displayed on screen or identifiable)
- Any visible landmarks, signs, or environmental cues that help identify where on the map this is

Return ONLY valid JSON:
{
  "map_name": "string or null",
  "spawn_location": "string description of the specific spawn point, or null",
  "landmarks_visible": ["list", "of", "visible", "landmarks/signs"] or null,
  "raw_text": "summary of any text visible on screen (HUD, signs, etc.)",
  "confidence": "high/medium/low"
}

Return ONLY the JSON object, no markdown, no explanation."""


MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
ALLOWED_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

async def _save_spawn_upload(file: UploadFile) -> str:
    """Save a spawn screenshot and return the path."""
    contents = await file.read()
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 50 MB)")

    try:
        img = Image.open(io.BytesIO(contents))
        img.verify()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid image file")

    os.makedirs(settings.media_upload_dir, exist_ok=True)
    if not file.filename or "." not in file.filename:
        raise HTTPException(status_code=400, detail="File extension required. Use: jpg, jpeg, png, or webp")
    ext = file.filename.rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail=f"File type '.{ext}' not allowed. Use: jpg, jpeg, png, or webp")
    filename = f"spawn_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.{ext}"
    filepath = os.path.join(settings.media_upload_dir, filename)

    with open(filepath, "wb") as f:
        f.write(contents)

    return filepath


@router.post("/parse", response_model=ParsedSpawnScreenshot)
async def parse_spawn_screenshot(file: UploadFile = File(...)):
    """Upload a spawn/map screenshot and identify the spawn location.
    Uses Claude CLI (OAuth) if available, otherwise falls back to API key.
    """
    filepath = await _save_spawn_upload(file)

    try:
        response_text = await _call_claude([filepath], SPAWN_PARSE_PROMPT)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[spawns] Claude error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail=f"Claude error: {type(e).__name__}")

    try:
        parsed = _extract_json(response_text)
    except (json.JSONDecodeError, ValueError):
        print(f"[spawns] Failed to parse Claude response: {response_text[:500]}")
        raise HTTPException(status_code=422, detail="Could not parse Claude response")

    return ParsedSpawnScreenshot(**parsed)


def link_run_to_spawn(run: Run, spawn: SpawnPoint) -> None:
    corrections = {"spawn_point_id": spawn.id}
    if not run.map_name:
        corrections["map_name"] = spawn.map_name
    run.spawn_point = spawn
    apply_run_corrections(run, corrections)


@router.post("/", response_model=SpawnPointOut, status_code=201)
def create_spawn(data: SpawnPointCreate, db: DBSession = Depends(get_db)):
    run = None
    if data.run_id is not None:
        run = db.get(Run, data.run_id)
        if run is None:
            raise HTTPException(status_code=422, detail="Run not found")
        if run.map_name and run.map_name.casefold() != data.map_name.casefold():
            raise HTTPException(status_code=422, detail="Run belongs to a different map")
    spawn = SpawnPoint(**data.model_dump(exclude_none=True))
    db.add(spawn)
    if run is not None:
        db.flush()
        link_run_to_spawn(run, spawn)
    db.commit()
    invalidate_heatmap_cache()
    db.refresh(spawn)
    return spawn


class CoordsUpdate(BaseModel):
    map_name: str
    spawn_location: str
    x: float = Field(ge=0, le=100, allow_inf_nan=False)
    y: float = Field(ge=0, le=100, allow_inf_nan=False)


@router.put("/update-coords")
def update_spawn_coords(body: CoordsUpdate, db: DBSession = Depends(get_db)):
    """Update x,y coordinates for a spawn point by map + location name."""
    q = db.query(SpawnPoint).filter(
        SpawnPoint.map_name == body.map_name,
        SpawnPoint.spawn_location == body.spawn_location,
    )
    spawns = q.all()

    if not spawns:
        raise HTTPException(status_code=404, detail=f"No spawn found for {body.map_name}/{body.spawn_location}")

    for s in spawns:
        s.x = body.x
        s.y = body.y

    db.commit()
    invalidate_heatmap_cache()
    return {"updated": len(spawns), "map": body.map_name, "location": body.spawn_location, "x": body.x, "y": body.y}


class CoordsUpdateById(BaseModel):
    id: int = Field(gt=0)
    x: float = Field(ge=0, le=100, allow_inf_nan=False)
    y: float = Field(ge=0, le=100, allow_inf_nan=False)


@router.put("/update-coords-by-id")
def update_spawn_coords_by_id(body: CoordsUpdateById, db: DBSession = Depends(get_db)):
    """Update x,y coordinates for a spawn point by its database ID."""
    spawn = db.query(SpawnPoint).filter(SpawnPoint.id == body.id).first()
    if not spawn:
        raise HTTPException(status_code=404, detail=f"Spawn #{body.id} not found")
    spawn.x = body.x
    spawn.y = body.y
    db.commit()
    invalidate_heatmap_cache()
    return {"updated": 1, "id": body.id, "x": body.x, "y": body.y}


class SpawnRename(BaseModel):
    id: int
    spawn_location: str


@router.put("/rename")
def rename_spawn(body: SpawnRename, db: DBSession = Depends(get_db)):
    """Rename a spawn point's display name."""
    spawn = db.query(SpawnPoint).filter(SpawnPoint.id == body.id).first()
    if not spawn:
        raise HTTPException(status_code=404, detail=f"Spawn #{body.id} not found")
    if len(body.spawn_location.strip()) > 200:
        raise HTTPException(status_code=400, detail="Spawn name too long (max 200 characters)")
    if not body.spawn_location.strip():
        raise HTTPException(status_code=400, detail="Spawn name cannot be empty")
    old_name = spawn.spawn_location
    spawn.spawn_location = body.spawn_location.strip()
    db.commit()
    invalidate_heatmap_cache()
    return {"id": body.id, "old_name": old_name, "new_name": spawn.spawn_location}


@router.get("/", response_model=list[SpawnPointOut])
def list_spawns(map_name: str = None, db: DBSession = Depends(get_db)):
    q = db.query(SpawnPoint)
    if map_name:
        q = q.filter(SpawnPoint.map_name == map_name)
    return q.order_by(SpawnPoint.created_at.desc()).all()


@router.get("/staging-counts")
def staging_counts(db: DBSession = Depends(get_db)) -> dict[str, int]:
    """Count distinct uncharted locations per map for the sidebar badges."""
    location = SpawnPoint.spawn_location
    map_name = func.coalesce(func.nullif(SpawnPoint.map_name, ""), "Unknown")
    counts = db.query(map_name, func.count(func.distinct(location))).filter(
        # SQLite GLOB preserves the case-sensitive prefixes shown in the map view.
        location.bool_op("GLOB")("VCTR//*") | location.bool_op("GLOB")("//VCTR.RDCT//*")
    ).group_by(map_name)
    return {name: count for name, count in counts}


@router.get("/heatmap")
def spawn_heatmap(
    map_variant: Optional[str] = None,
    db: DBSession = Depends(get_db),
):
    """Get spawn frequency data grouped by map + location for heatmap visualization."""
    # The aggregate result is cached. Variant slices are cheap and must not
    # overwrite the shared roll-up.
    if (
        map_variant is None
        and _heatmap_cache["data"] is not None
        and (_time.time() - _heatmap_cache["ts"]) < _HEATMAP_TTL
    ):
        return _heatmap_cache["data"]

    spawns = db.query(SpawnPoint).options(
        joinedload(SpawnPoint.runs).joinedload(Run.runner)
    ).all()

    maps: dict[str, dict[str, dict]] = {}
    for s in spawns:
        map_key = s.map_name or "Unknown"
        loc_key = s.spawn_location or "Unknown"

        if map_key not in maps:
            maps[map_key] = {}
        if loc_key not in maps[map_key]:
            maps[map_key][loc_key] = {
                "location": loc_key,
                "x": s.x,
                "y": s.y,
                "count": 0,
                "runs_survived": 0,
                "runs_died": 0,
                "total_loot": 0,
                "total_time": 0,
                "total_kills": 0,
                "pve_kills": 0,
                "runner_kills": 0,
                "total_deaths": 0,
                "total_revives": 0,
                "best_loot": None,
                "worst_loot": None,
                "longest_run": None,
                "shortest_run": None,
                "weapons": [],
                "shells": [],
                "killed_by": [],
                "last_played": None,
                "loot_values": [],
                "known_loot": 0,
                "known_time": 0,
                "outcomes": [],
            }

        entry = maps[map_key][loc_key]
        if s.x is not None:
            entry["x"] = s.x
            entry["y"] = s.y
        for run in s.runs:
            if map_variant and (run.map_variant or "").lower() != map_variant.lower():
                continue
            entry["count"] += 1
            entry["outcomes"].append((run.date.isoformat() if run.date else "", run.id, run.survived))
            if run.survived is not None:
                if run.survived:
                    entry["runs_survived"] += 1
                else:
                    entry["runs_died"] += 1
            loot = run.loot_value_total or 0
            duration = run.duration_seconds or 0
            entry["total_loot"] += loot
            entry["total_time"] += duration
            entry["known_loot"] += int(run.loot_value_total is not None)
            entry["known_time"] += int(run.duration_seconds is not None)
            entry["pve_kills"] += run.combatant_eliminations or 0
            entry["runner_kills"] += run.runner_eliminations or 0
            entry["total_kills"] += (run.combatant_eliminations or 0) + (run.runner_eliminations or 0)
            entry["total_deaths"] += run.deaths or 0
            entry["total_revives"] += run.crew_revives or 0

            # Track best/worst loot
            if run.loot_value_total is not None and (entry["best_loot"] is None or loot > entry["best_loot"]):
                entry["best_loot"] = loot
            if run.loot_value_total is not None and (entry["worst_loot"] is None or loot < entry["worst_loot"]):
                entry["worst_loot"] = loot

            # Track longest/shortest run
            if duration > 0:
                if entry["longest_run"] is None or duration > entry["longest_run"]:
                    entry["longest_run"] = duration
                if entry["shortest_run"] is None or duration < entry["shortest_run"]:
                    entry["shortest_run"] = duration

            # Track weapons
            if run.primary_weapon:
                entry["weapons"].append(run.primary_weapon)

            # Track shells
            if run.runner and run.runner.name:
                entry["shells"].append(run.runner.name)

            # Track killers
            if run.killed_by:
                entry["killed_by"].append({"name": run.killed_by, "damage": run.killed_by_damage})

            # Track last played
            if run.date:
                date_str = run.date.isoformat() if hasattr(run.date, 'isoformat') else str(run.date)
                if entry["last_played"] is None or date_str > entry["last_played"]:
                    entry["last_played"] = date_str

    result = []
    for mn, locations in maps.items():
        loc_list = list(locations.values())
        for loc in loc_list:
            total = loc["runs_survived"] + loc["runs_died"]
            loc["survival_rate"] = round(loc["runs_survived"] / total * 100, 1) if total else None
            loc["avg_loot"] = round(loc["total_loot"] / loc["known_loot"], 0) if loc["known_loot"] else None
            loc["avg_time"] = round(loc["total_time"] / loc["known_time"]) if loc["known_time"] else None
            loc["current_streak"] = 0
            for _, _, survived in sorted(loc.pop("outcomes"), reverse=True):
                if survived is not True:
                    break
                loc["current_streak"] += 1

            # Most used weapon at this spawn
            weapons = loc.pop("weapons")
            if weapons:
                from collections import Counter
                loc["fav_weapon"] = Counter(weapons).most_common(1)[0][0]
            else:
                loc["fav_weapon"] = None

            # Most used shell
            shells = loc.pop("shells")
            if shells:
                from collections import Counter
                loc["fav_shell"] = Counter(shells).most_common(1)[0][0]
            else:
                loc["fav_shell"] = None

            # Clean up internal tracking
            loc.pop("loot_values", None)
        result.append({
            "map": mn,
            "total_spawns": sum(l["count"] for l in loc_list),
            "locations": sorted(loc_list, key=lambda x: x["count"], reverse=True),
        })

    result_sorted = sorted(result, key=lambda x: x["total_spawns"], reverse=True)
    if map_variant is None:
        _heatmap_cache["data"] = result_sorted
        _heatmap_cache["ts"] = _time.time()
    return result_sorted
