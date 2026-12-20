import io
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from PIL import Image
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import desc, func

from ..database import get_db
from ..game_profiles import canonical_shell_name, get_game_profile
from ..models import Run, Runner, Loadout, SpawnPoint, Session as RunSession
from ..schemas import RunCreate, RunUpdate, RunOut, PaginatedRunsResponse
from ..run_evidence import apply_run_corrections, supports_map_variant

router = APIRouter()


@router.get("/", response_model=PaginatedRunsResponse)
def list_runs(
    limit: int = Query(21, ge=1, le=500),
    offset: int = Query(0, ge=0),
    map_name: Optional[str] = None,
    map_variant: Optional[str] = None,
    survived: Optional[bool] = None,
    runner_id: Optional[int] = None,
    grade: Optional[str] = None,
    is_favorite: Optional[bool] = None,
    is_ranked: Optional[bool] = None,
    db: Session = Depends(get_db),
):
    q = db.query(Run).options(joinedload(Run.runner), joinedload(Run.spawn_point))
    if map_name:
        q = q.filter(Run.map_name == map_name)
    if map_variant:
        q = q.filter(func.lower(Run.map_variant) == map_variant.lower())
    if survived is not None:
        q = q.filter(Run.survived == survived)
    if runner_id:
        q = q.filter(Run.runner_id == runner_id)
    if grade:
        q = q.filter(Run.grade == grade)
    if is_favorite is not None:
        q = q.filter(Run.is_favorite == is_favorite)
    if is_ranked is not None:
        q = q.filter(Run.is_ranked == is_ranked)

    total = q.count()
    items = q.order_by(desc(Run.date), desc(Run.id)).offset(offset).limit(limit).all()

    # Distinct maps (unfiltered) for filter dropdown
    map_rows = db.query(Run.map_name).filter(Run.map_name.isnot(None)).distinct().all()
    maps = sorted([r[0] for r in map_rows])

    return PaginatedRunsResponse(items=items, total=total, maps=maps)


@router.get("/recent", response_model=list[RunOut])
def recent_runs(limit: int = Query(10, ge=1, le=50), db: Session = Depends(get_db)):
    return (
        db.query(Run)
        .options(joinedload(Run.runner), joinedload(Run.spawn_point))
        .order_by(desc(Run.date), desc(Run.id))
        .limit(limit)
        .all()
    )


@router.get("/vault-values")
def vault_values(db: Session = Depends(get_db)):
    """Lightweight endpoint: just vault_value for the chart, oldest first."""
    rows = (
        db.query(Run.vault_value)
        .filter(Run.vault_value.isnot(None))
        .order_by(Run.date.asc())
        .all()
    )
    return [{"value": r[0]} for r in rows]


@router.get("/{run_id}", response_model=RunOut)
def get_run(run_id: int, db: Session = Depends(get_db)):
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@router.post("/", response_model=RunOut, status_code=201)
def create_run(data: RunCreate, db: Session = Depends(get_db)):
    values = data.model_dump(exclude_unset=True)
    if values.get("date") is None:
        values.pop("date", None)
    _validate_relationships(values, db)
    run = Run(**values)
    db.add(run)
    db.commit()
    if values.get("spawn_point_id") is not None:
        from .spawns import invalidate_heatmap_cache
        invalidate_heatmap_cache()
    db.refresh(run)
    return run


@router.put("/{run_id}", response_model=RunOut)
def update_run(run_id: int, data: RunUpdate, db: Session = Depends(get_db)):
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    values = data.model_dump(exclude_unset=True)
    if "date" in values and values["date"] is None:
        raise HTTPException(status_code=422, detail="date cannot be null")
    if "map_name" in values and values["map_name"] != run.map_name and "spawn_point_id" not in values:
        values["spawn_point_id"] = None
    _validate_relationships(values, db, run)
    if "runner_id" in values:
        run.runner = db.get(Runner, values["runner_id"]) if values["runner_id"] else None
    apply_run_corrections(run, values)
    db.commit()
    from .spawns import invalidate_heatmap_cache
    invalidate_heatmap_cache()
    db.refresh(run)
    return run


@router.post("/{run_id}/reprocess")
def reprocess_run(run_id: int, db: Session = Depends(get_db)):
    """Queue a fresh read of saved screenshots with the active Marathon profile."""
    from . import capture_api
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    source = run.capture_source or run.recording_path
    if not source:
        raise HTTPException(status_code=400, detail="This run has no saved capture evidence")
    engine = capture_api._get_engine()
    try:
        with engine._recording_lock:
            engine.queue_reprocess(source, run_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    return {"status": "queued", "run_id": run_id}


def _validate_relationships(values: dict, db: Session, run: Run | None = None) -> None:
    if "shell_name" in values:
        if "runner_id" in values:
            raise HTTPException(status_code=422, detail="Supply one of shell_name and runner_id")
        label = values.pop("shell_name")
        name = canonical_shell_name(get_game_profile(), label)
        if label is not None and name is None:
            raise HTTPException(status_code=422, detail="Unknown shell in the active Marathon profile")
        values["runner_id"] = Runner.for_shell(db, name).id if name else None
    for field, model in (
        ("runner_id", Runner), ("loadout_id", Loadout),
        ("spawn_point_id", SpawnPoint), ("session_id", RunSession),
    ):
        identifier = values.get(field)
        if identifier is not None and db.get(model, identifier) is None:
            raise HTTPException(status_code=422, detail=f"Unknown {field}")
    spawn_id = values.get("spawn_point_id")
    if spawn_id is not None:
        spawn = db.get(SpawnPoint, spawn_id)
        map_name = values.get("map_name", run.map_name if run is not None else None)
        if map_name is None:
            values["map_name"] = spawn.map_name
        elif map_name.casefold() != spawn.map_name.casefold():
            raise HTTPException(status_code=422, detail="Spawn point belongs to a different map")
    if values.get("map_variant") is not None:
        map_name = values.get("map_name", run.map_name if run is not None else None)
        if not supports_map_variant(map_name):
            raise HTTPException(status_code=422, detail="Day and Night variants apply only to Dire Marsh")


@router.get("/{run_id}/evidence/{field}")
def run_evidence_image(run_id: int, field: str, db: Session = Depends(get_db),
                       observation: Annotated[int | None, Query(ge=0, le=7)] = None):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    item = (run.field_evidence or {}).get(field)
    if observation is not None:
        alternatives = item.get("observations") if isinstance(item, dict) else None
        if not isinstance(alternatives, list) or not 0 <= observation < min(len(alternatives), 8):
            raise HTTPException(status_code=404, detail="This reading is unavailable")
        item = alternatives[observation]
    if not isinstance(item, dict) or not isinstance(item.get("image_path"), str) or not item["image_path"]:
        raise HTTPException(status_code=404, detail="No source image for this field")
    from ..config import _DATA_DIR, _STORAGE_DIR, settings
    from .settings_api import get_config_value
    roots = [Path(_DATA_DIR), Path(_STORAGE_DIR), Path(settings.media_upload_dir)]
    custom = get_config_value("storage_path")
    if custom:
        roots.append(Path(custom))
    path = Path(item["image_path"]).resolve()
    if not any(path.is_relative_to(root.resolve()) for root in roots):
        raise HTTPException(status_code=403, detail="Evidence source is outside application storage")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Evidence source image is missing")
    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            bbox = item.get("bbox")
            if bbox is not None:
                if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                    raise ValueError("Invalid evidence crop")
                left, top, right, bottom = [int(value) for value in bbox]
                left, top = max(0, left), max(0, top)
                right, bottom = min(image.width, right), min(image.height, bottom)
                if right <= left or bottom <= top:
                    raise ValueError("Empty evidence crop")
                image = image.crop((left, top, right, bottom))
            output = io.BytesIO()
            image.save(output, "JPEG", quality=95)
    except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
        raise HTTPException(status_code=422, detail="Evidence source could not be read")
    return Response(output.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/unviewed/count")
def unviewed_count(db: Session = Depends(get_db)):
    """Get count of unviewed runs."""
    count = db.query(func.count(Run.id)).filter(Run.viewed == False).scalar()
    return JSONResponse(content={"count": count})


@router.post("/{run_id}/viewed")
def mark_viewed(run_id: int, db: Session = Depends(get_db)):
    """Mark a run as viewed."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    run.viewed = True
    db.commit()
    return JSONResponse(content={"status": "ok"})


@router.post("/viewed/all")
def mark_all_viewed(db: Session = Depends(get_db)):
    """Mark all runs as viewed."""
    db.query(Run).filter(Run.viewed == False).update({"viewed": True})
    db.commit()
    return JSONResponse(content={"status": "ok"})


@router.post("/{run_id}/favorite")
def toggle_favorite(run_id: int, db: Session = Depends(get_db)):
    """Toggle favorite status on a run."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    run.is_favorite = not run.is_favorite
    db.commit()
    return JSONResponse(content={"status": "ok", "is_favorite": run.is_favorite})
