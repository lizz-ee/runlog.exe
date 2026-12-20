from typing import Optional
from collections import Counter

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session, load_only
from sqlalchemy import func, desc, Integer

from ..database import get_db
from ..models import Run, Runner
from ..schemas import OverviewStats, MapTime
from ..utils import calc_kd, calc_survival_rate
from .squad import squad_members_for_runs

router = APIRouter()


def _kd_aggregates():
    paired = Run.runner_eliminations.isnot(None) & Run.deaths.isnot(None)
    return (
        func.count().filter(paired).label("known_kd_samples"),
        func.sum(Run.runner_eliminations).filter(paired).label("paired_kills"),
        func.sum(Run.deaths).filter(paired).label("paired_deaths"),
    )


@router.get("/overview", response_model=OverviewStats)
def get_overview_stats(db: Session = Depends(get_db)):
    # Single aggregation query instead of loading all runs into Python
    agg = db.query(
        func.count(Run.id).label("total"),
        func.sum(func.cast(Run.survived == True, Integer)).label("survived"),
        func.coalesce(func.sum(Run.combatant_eliminations), 0).label("pve_kills"),
        func.coalesce(func.sum(Run.runner_eliminations), 0).label("pvp_kills"),
        func.coalesce(func.sum(Run.deaths), 0).label("deaths"),
        *_kd_aggregates(),
        func.coalesce(func.sum(Run.assists), 0).label("assists"),
        func.coalesce(func.sum(Run.crew_revives), 0).label("revives"),
        func.coalesce(func.sum(Run.loot_value_total), 0).label("loot"),
        func.coalesce(func.sum(Run.duration_seconds), 0).label("total_time"),
        func.count(Run.survived).label("known_outcomes"),
        func.count(Run.loot_value_total).label("known_loot"),
        func.count(Run.duration_seconds).label("known_time"),
        func.count(Run.combatant_eliminations).label("known_pve_kills"),
        func.count(Run.runner_eliminations).label("known_runner_kills"),
        func.count(Run.crew_revives).label("known_revives"),
        func.count(Run.deaths).label("known_deaths"),
        func.avg(Run.combatant_eliminations + Run.runner_eliminations).label("average_kills"),
        func.max(Run.loot_value_total).label("best_loot"),
        func.min(Run.loot_value_total).label("worst_loot"),
        func.max(Run.duration_seconds).label("longest_run"),
        func.min(Run.duration_seconds).label("shortest_run"),
    ).first()

    total = agg.total or 0
    if total == 0:
        return OverviewStats()

    survived = agg.survived or 0
    pve_kills = agg.pve_kills
    pvp_kills = agg.pvp_kills
    kills = pve_kills + pvp_kills
    deaths = agg.deaths
    assists = agg.assists
    revives = agg.revives
    loot = agg.loot
    total_time = agg.total_time
    kd = calc_kd(agg.paired_kills or 0, agg.paired_deaths or 0)

    # Favorite map — single GROUP BY query
    fav_map_row = db.query(Run.map_name, func.count(Run.id).label("cnt")).filter(
        Run.map_name.isnot(None)
    ).group_by(Run.map_name).order_by(desc("cnt"), Run.map_name).first()
    fav_map = fav_map_row[0] if fav_map_row else None

    # Favorite runner — single GROUP BY + join
    shell_name = func.trim(Runner.name)
    fav_runner_row = db.query(func.min(shell_name), func.count(Run.id).label("cnt")).select_from(Run).join(
        Runner, Run.runner_id == Runner.id
    ).filter(shell_name != "").group_by(func.lower(shell_name)).order_by(desc("cnt"), func.lower(shell_name)).first()
    fav_runner_name = fav_runner_row[0] if fav_runner_row else None

    # Favorite weapon — single GROUP BY query
    fav_weapon_row = db.query(Run.primary_weapon, func.count(Run.id).label("cnt")).filter(
        Run.primary_weapon != ""
    ).group_by(Run.primary_weapon).order_by(desc("cnt"), Run.primary_weapon).first()
    fav_weapon = fav_weapon_row[0] if fav_weapon_row else None

    mate_rows = db.query(Run.squad_members, Run.player_gamertag).all()
    mate_counts: dict[str, int] = {}
    mate_display: dict[str, str] = {}
    for _, base, name in squad_members_for_runs(mate_rows):
        mate_counts[base] = mate_counts.get(base, 0) + 1
        if base not in mate_display or ('#' in name and '#' not in mate_display[base]):
            mate_display[base] = name
    fav_base = max(mate_counts, key=mate_counts.get) if mate_counts else None
    fav_mate = mate_display.get(fav_base) if fav_base else None
    fav_mate_runs = mate_counts.get(fav_base, 0) if fav_base else 0

    # Time by map — single GROUP BY query
    map_time_rows = db.query(
        Run.map_name, func.sum(Run.duration_seconds).label("total_s")
    ).filter(Run.map_name.isnot(None), Run.duration_seconds.isnot(None)).group_by(
        Run.map_name
    ).order_by(desc("total_s")).all()
    time_by_map = [MapTime(map_name=r[0], total_seconds=r[1] or 0) for r in map_time_rows]

    return OverviewStats(
        total_runs=total,
        total_survived=survived,
        survival_rate=calc_survival_rate(survived, agg.known_outcomes),
        total_kills=kills,
        total_pve_kills=pve_kills,
        total_pvp_kills=pvp_kills,
        total_deaths=deaths,
        total_assists=assists,
        total_revives=revives,
        kd_ratio=kd,
        known_kd_samples=agg.known_kd_samples,
        total_loot_value=round(loot, 2),
        avg_kills_per_run=round(agg.average_kills, 1) if agg.average_kills is not None else 0,
        avg_loot_per_run=round(loot / agg.known_loot, 1) if agg.known_loot else 0,
        best_loot=agg.best_loot,
        worst_loot=agg.worst_loot,
        longest_run=agg.longest_run,
        shortest_run=agg.shortest_run,
        known_outcomes=agg.known_outcomes,
        known_loot=agg.known_loot,
        known_time=agg.known_time,
        known_pve_kills=agg.known_pve_kills,
        known_runner_kills=agg.known_runner_kills,
        known_deaths=agg.known_deaths,
        known_revives=agg.known_revives,
        favorite_map=fav_map,
        favorite_runner=fav_runner_name,
        favorite_shell=fav_runner_name,
        favorite_weapon=fav_weapon,
        favorite_squad_mate=fav_mate,
        favorite_squad_mate_runs=fav_mate_runs,
        total_time_seconds=total_time,
        time_by_map=time_by_map,
    )


@router.get("/by-map")
def stats_by_map(
    map_variant: Optional[str] = None,
    db: Session = Depends(get_db),
):
    from sqlalchemy.orm import load_only
    query = db.query(Run).options(load_only(
        Run.map_name, Run.survived, Run.combatant_eliminations, Run.runner_eliminations,
        Run.deaths, Run.loot_value_total, Run.duration_seconds, Run.map_variant,
        Run.runner_id, Run.primary_weapon, Run.crew_revives,
        Run.squad_members, Run.player_gamertag,
    )).filter(Run.map_name.isnot(None))
    if map_variant:
        query = query.filter(func.lower(Run.map_variant) == map_variant.lower())
    runs = query.all()
    runner_names = {identifier: name.strip() for identifier, name in db.query(Runner.id, Runner.name)}
    display_names = {name.casefold(): name for name in sorted(runner_names.values(), reverse=True)}
    mates_by_map = {}
    for run, identity, display in squad_members_for_runs(runs):
        counts, labels = mates_by_map.setdefault(run.map_name, (Counter(), {}))
        counts[identity] += 1
        labels[identity] = display
    maps: dict[str, dict] = {}
    for r in runs:
        if r.map_name not in maps:
            maps[r.map_name] = {
                "map": r.map_name, "runs": 0, "survived": 0,
                "pve_kills": 0, "pvp_kills": 0, "deaths": 0,
                "loot": 0, "time": 0,
                "total_revives": 0, "longest_run": None, "shortest_run": None,
                "best_loot": None, "worst_loot": None,
                "known_outcomes": 0, "known_loot": 0, "known_time": 0,
                "known_runner_kills": 0, "known_pve_kills": 0, "known_deaths": 0, "known_revives": 0,
                "known_kd_samples": 0, "paired_kills": 0, "paired_deaths": 0,
                "shell_counts": Counter(), "weapon_counts": Counter(),
            }
        m = maps[r.map_name]
        m["runs"] += 1
        m["survived"] += 1 if r.survived else 0
        m["known_outcomes"] += int(r.survived is not None)
        m["known_loot"] += int(r.loot_value_total is not None)
        m["known_time"] += int(r.duration_seconds is not None)
        m["known_runner_kills"] += int(r.runner_eliminations is not None)
        m["known_pve_kills"] += int(r.combatant_eliminations is not None)
        m["known_deaths"] += int(r.deaths is not None)
        m["known_revives"] += int(r.crew_revives is not None)
        if r.runner_eliminations is not None and r.deaths is not None:
            m["known_kd_samples"] += 1
            m["paired_kills"] += r.runner_eliminations
            m["paired_deaths"] += r.deaths
        m["pve_kills"] += r.combatant_eliminations or 0
        m["pvp_kills"] += r.runner_eliminations or 0
        m["deaths"] += r.deaths or 0
        m["loot"] += r.loot_value_total or 0
        m["time"] += r.duration_seconds or 0
        m["total_revives"] += r.crew_revives or 0
        if r.loot_value_total is not None:
            m["best_loot"] = max(m["best_loot"], r.loot_value_total) if m["best_loot"] is not None else r.loot_value_total
            m["worst_loot"] = min(m["worst_loot"], r.loot_value_total) if m["worst_loot"] is not None else r.loot_value_total
        if r.duration_seconds is not None:
            m["longest_run"] = max(m["longest_run"], r.duration_seconds) if m["longest_run"] is not None else r.duration_seconds
            m["shortest_run"] = min(m["shortest_run"], r.duration_seconds) if m["shortest_run"] is not None else r.duration_seconds
        if r.runner_id in runner_names:
            m["shell_counts"][runner_names[r.runner_id].casefold()] += 1
        if r.primary_weapon:
            m["weapon_counts"][r.primary_weapon] += 1
    for m in maps.values():
        m["survival_rate"] = calc_survival_rate(m["survived"], m["known_outcomes"])
        total_kills = m["pve_kills"] + m["pvp_kills"]
        m["kills"] = total_kills
        m["total_pve_kills"] = m["pve_kills"]
        m["total_pvp_kills"] = m["pvp_kills"]
        m["kd"] = calc_kd(m.pop("paired_kills"), m.pop("paired_deaths"))
        m["avg_loot"] = round(m["loot"] / m["known_loot"], 0) if m["known_loot"] else 0
        m["avg_time"] = round(m["time"] / m["known_time"]) if m["known_time"] else 0
        shell_counts = m.pop("shell_counts")
        weapon_counts = m.pop("weapon_counts")
        favorite = min(shell_counts, key=lambda name: (-shell_counts[name], name)) if shell_counts else None
        m["favorite_shell"] = display_names.get(favorite)
        m["favorite_weapon"] = weapon_counts.most_common(1)[0][0] if weapon_counts else None
        mate_counts, mate_names = mates_by_map.get(m["map"], (Counter(), {}))
        m["favorite_squad_mate"] = mate_names[mate_counts.most_common(1)[0][0]] if mate_counts else None
    return list(maps.values())


@router.get("/by-runner")
def stats_by_runner(db: Session = Depends(get_db)):
    # Older databases can have several Runner IDs for the same displayed shell.
    name = func.coalesce(func.trim(Runner.name), "Unknown")
    shell = func.lower(name)
    base = db.query(Run).outerjoin(Runner, Run.runner_id == Runner.id).filter(Run.runner_id.isnot(None))
    def total(column):
        return func.coalesce(func.sum(column), 0)

    rows = base.with_entities(
        shell.label("shell_key"), func.min(name).label("runner_name"), func.min(Run.runner_id).label("runner_id"),
        func.count().label("runs"), total(Run.survived.cast(Integer)).label("survived"),
        total(Run.kills).label("kills"), total(Run.runner_eliminations).label("pvp_kills"),
        total(Run.combatant_eliminations).label("pve_kills"), total(Run.deaths).label("deaths"),
        total(Run.crew_revives).label("revives"), total(Run.loot_value_total).label("loot"),
        total(Run.duration_seconds).label("time"), func.count(Run.survived).label("known_outcomes"),
        func.count(Run.loot_value_total).label("known_loot"), func.count(Run.duration_seconds).label("known_time"),
        func.count(Run.runner_eliminations).label("known_runner_kills"),
        func.count(Run.combatant_eliminations).label("known_pve_kills"), func.count(Run.deaths).label("known_deaths"),
        func.count(Run.crew_revives).label("known_revives"), *_kd_aggregates(),
    ).group_by(shell).all()
    favorites = {}
    for key, weapon in base.with_entities(shell, Run.primary_weapon).filter(
        Run.primary_weapon != ""
    ).group_by(shell, Run.primary_weapon).order_by(func.count().desc(), Run.primary_weapon):
        favorites.setdefault(key, weapon)

    runners = []
    for row in rows:
        s = dict(row._mapping)
        s["favorite_weapon"] = favorites.get(s.pop("shell_key"))
        s["survival_rate"] = calc_survival_rate(s["survived"], s["known_outcomes"])
        s["kd"] = calc_kd(s.pop("paired_kills") or 0, s.pop("paired_deaths") or 0)
        s["avg_loot"] = round(s["loot"] / s["known_loot"]) if s["known_loot"] else 0
        s["avg_time"] = round(s["time"] / s["known_time"]) if s["known_time"] else 0
        # Keep the historical score comparable to earlier builds.
        surv_factor = s["survival_rate"] / 100
        rkill_factor = min(s["pvp_kills"] / s["runs"] / 5, 1.0)
        pve_factor = min(s["pve_kills"] / s["runs"] / 10, 1.0)
        revive_factor = min(s["revives"] / s["runs"] / 3, 1.0)
        loot_factor = min(s["avg_loot"] / 5000, 1.0) if s["avg_loot"] > 0 else 0  # cap at $5k
        s["score"] = round(s["runs"] * (0.10 + 0.35 * surv_factor + 0.25 * rkill_factor + 0.05 * pve_factor + 0.10 * revive_factor + 0.15 * loot_factor), 2)

        runners.append(s)
    return sorted(runners, key=lambda x: (-x["score"], x["runner_name"]))


@router.get("/trends")
def stats_trends(days_back: int = 0, db: Session = Depends(get_db)):
    """Daily aggregated stats for trend charts. Optional days_back filter (0 = all)."""
    from sqlalchemy.orm import load_only
    q = db.query(Run).options(
        load_only(Run.date, Run.survived, Run.kills, Run.deaths, Run.loot_value_total)
    )
    if days_back > 0:
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
        q = q.filter(Run.date >= cutoff)
    runs = q.order_by(Run.date).all()
    days_map: dict[str, dict] = {}
    for r in runs:
        day = r.date.strftime("%Y-%m-%d") if r.date else "unknown"
        if day not in days_map:
            days_map[day] = {"date": day, "runs": 0, "survived": 0, "kills": 0, "deaths": 0, "loot": 0}
        d = days_map[day]
        d["runs"] += 1
        d["survived"] += 1 if r.survived else 0
        d["kills"] += r.kills or 0
        d["deaths"] += r.deaths or 0
        d["loot"] += r.loot_value_total or 0
    return list(days_map.values())
