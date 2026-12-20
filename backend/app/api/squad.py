from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session, load_only

from ..database import get_db
from ..models import Run
from ..utils import observed_kd, observed_outcomes, observed_total

router = APIRouter()


def squad_members_for_runs(runs):
    """Resolve bare OCR names only when their full discriminator is unambiguous."""
    full_tags = {}
    for run in runs:
        names = list(run.squad_members or []) + [run.player_gamertag]
        for name in names:
            if isinstance(name, str) and "#" in name:
                normalized = name.strip().casefold()
                full_tags.setdefault(normalized.split("#")[0], set()).add(normalized)

    def identity(name):
        normalized = name.strip().casefold()
        alternatives = full_tags.get(normalized, set())
        return next(iter(alternatives)) if "#" not in normalized and len(alternatives) == 1 else normalized

    for run in runs:
        self_identity = identity(run.player_gamertag) if run.player_gamertag else None
        members = {}
        for name in run.squad_members or []:
            if not isinstance(name, str) or not name.strip():
                continue
            key = identity(name)
            if key != self_identity and (key not in members or "#" in name):
                members[key] = name.strip()
        for key, display in members.items():
            yield run, key, display


@router.get("/stats")
def get_squad_stats(limit: int = Query(7, ge=1, le=7), db: Session = Depends(get_db)):
    """Top squad mates by runs together, with per-mate stats."""
    runs = db.query(Run).options(load_only(
        Run.player_gamertag, Run.squad_members, Run.survived,
        Run.combatant_eliminations, Run.runner_eliminations,
        Run.deaths, Run.crew_revives, Run.loot_value_total,
        Run.duration_seconds,
    )).all()
    if not runs:
        return []

    runs_by_mate = {}
    display_names = {}
    for run, key, name in squad_members_for_runs(runs):
        runs_by_mate.setdefault(key, []).append(run)
        if key not in display_names or "#" in name:
            display_names[key] = name

    overall_survival = observed_outcomes(runs)["survival_rate"]
    mates = []
    for key, shared_runs in runs_by_mate.items():
        outcomes = observed_outcomes(shared_runs)
        survival = outcomes["survival_rate"]
        mate = {"gamertag": display_names[key], "runs": len(shared_runs), **outcomes}
        mate["survival_diff"] = round(survival - overall_survival, 1) if survival is not None else None
        mate["kd"], mate["known_kd_samples"] = observed_kd(shared_runs)

        for field, source in (
            ("pve_kills", "combatant_eliminations"), ("pvp_kills", "runner_eliminations"),
            ("deaths", "deaths"), ("revives", "crew_revives"),
            ("loot", "loot_value_total"), ("time", "duration_seconds"),
        ):
            values = [value for run in shared_runs if (value := getattr(run, source)) is not None]
            mate[field] = sum(values) if values else None
            mate[f"known_{field}"] = len(values)

        complete_kills = [
            run.combatant_eliminations + run.runner_eliminations for run in shared_runs
            if run.combatant_eliminations is not None and run.runner_eliminations is not None
        ]
        mate["known_kills"] = len(complete_kills)
        mate["kills"] = observed_total(complete_kills)
        mate["avg_kills"] = round(mate["kills"] / len(complete_kills), 1) if complete_kills else None
        for field in ("loot", "time"):
            known = mate[f"known_{field}"]
            mate[f"avg_{field}"] = round(mate[field] / known) if known else None

        # Retain the original ranking weights for frequency, survival and loot.
        loot_factor = max(0, min((mate["avg_loot"] or 0) / 5000, 1))
        mate["score"] = round(len(shared_runs) * (0.20 + 0.50 * (survival or 0) / 100 + 0.30 * loot_factor), 2)
        mates.append(mate)

    return sorted(mates, key=lambda mate: (-mate["score"], mate["gamertag"].casefold()))[:limit]
