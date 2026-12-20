"""
UPLINK — AI tactical advisor for Marathon gameplay.

Provides:
- Session summary stats (pure DB)
- Performance trend data (pure DB)
- AI-generated briefings (Haiku)
- Interactive chat with tool access (Haiku)
"""

import hashlib
import json
import os
import subprocess
import shutil
from datetime import datetime, timedelta, timezone
from typing import Generator

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import Integer, cast, func

from ..database import get_db, SessionLocal
from ..models import Run, Runner, SpawnPoint, Session as SessionModel
from ..config import settings
from .. import ai_client
from ..utils import calc_survival_rate, observed_kd, observed_outcomes, observed_total

router = APIRouter()

# ── Session code formatter ──────────────────────────────────────
def format_session_code(session_index: int) -> str:
    """Convert a 1-based session index to :NNA: format.

    :01A: through :99A: (1-99)
    :01B: through :99B: (100-198)
    ...
    :01Z: through :99Z: (2475-2574)
    :01AA: through :99AA: (2575+)
    """
    if session_index <= 0:
        return ":??:"
    idx = session_index - 1  # 0-based

    if idx < 26 * 99:
        # Single letter suffix: A-Z
        letter_idx = idx // 99
        num = (idx % 99) + 1
        return f":{num:02d}{chr(65 + letter_idx)}:"
    else:
        # Double letter suffix: AA, AB, etc.
        remaining = idx - (26 * 99)
        first = remaining // (99 * 26)
        second = (remaining // 99) % 26
        num = (remaining % 99) + 1
        return f":{num:02d}{chr(65 + first)}{chr(65 + second)}:"


def _session_indices(db: Session):
    rows = db.query(SessionModel.id).join(Run, Run.session_id == SessionModel.id).distinct().order_by(SessionModel.id)
    return {sid: index for index, (sid,) in enumerate(rows, 1)}


def get_session_index(db: Session, session_id: int) -> int:
    """Get the 1-based index of a session among sessions that have runs."""
    return _session_indices(db).get(session_id, 0)


# ── Briefing cache ──────────────────────────────────────────────
import threading
_briefing_cache = {"revision": None, "text": None}
_briefing_lock = threading.Lock()


# ═══════════════════════════════════════════════════════════════
# TOOL FUNCTIONS — read-only DB queries the AI can call
# ═══════════════════════════════════════════════════════════════

def _observed_average(runs, field, digits=0):
    values = [getattr(run, field) for run in runs if getattr(run, field) is not None]
    return round(sum(values) / len(values), digits) if values else None


def _outcome(survived):
    if survived is None:
        return "unconfirmed"
    return "extracted" if survived else "eliminated"


def tool_get_overview_stats(db: Session, **kwargs) -> dict:
    """Career-wide stats summary."""
    runs = db.query(Run.survived, Run.runner_eliminations, Run.combatant_eliminations, Run.deaths,
                    Run.loot_value_total, Run.duration_seconds).all()
    if not runs:
        return {"total_runs": 0, "message": "No runs recorded yet."}
    kd, known_kd = observed_kd(runs)
    loot = observed_total(r.loot_value_total for r in runs)
    time_s = observed_total(r.duration_seconds for r in runs)
    complete_kills = [r.runner_eliminations + r.combatant_eliminations for r in runs
                      if r.runner_eliminations is not None and r.combatant_eliminations is not None]
    return {
        "total_runs": len(runs),
        **observed_outcomes(runs),
        "total_runner_kills": observed_total(r.runner_eliminations for r in runs),
        "total_pve_kills": observed_total(r.combatant_eliminations for r in runs),
        "kd_ratio": kd, "known_kd_samples": known_kd,
        "total_loot": round(loot) if loot is not None else None,
        "total_time_minutes": round(time_s / 60) if time_s is not None else None,
        "avg_loot_per_run": _observed_average(runs, "loot_value_total"),
        "avg_kills_per_run": round(sum(complete_kills) / len(complete_kills), 1) if complete_kills else None,
    }


def tool_get_session_summary(db: Session, session_id: int = None, **kwargs) -> dict:
    """Stats for a specific session (defaults to latest)."""
    if session_id:
        session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    else:
        session = db.query(SessionModel).order_by(SessionModel.id.desc()).first()
    if not session:
        return {"error": "No session found", "session_code": ":??:"}

    session_idx = get_session_index(db, session.id)
    session_code = format_session_code(session_idx) if session_idx > 0 else ":??:"

    # If no new session has been created this app launch, this is recalled data
    from ..main import current_session_id
    if current_session_id is None and not session_id:
        session_code = "RECALL//" + session_code

    runs = db.query(
        Run.survived, Run.runner_eliminations, Run.combatant_eliminations, Run.deaths, Run.crew_revives,
        Run.loot_value_total, Run.duration_seconds, Run.map_name, Run.grade, Run.kills, Runner.name.label("shell"),
    ).outerjoin(Runner, Run.runner_id == Runner.id).filter(Run.session_id == session.id).all()
    total = len(runs)
    if total == 0:
        return {"session_id": session.id, "session_code": session_code,
                "date": str(session.started_at), "run_count": 0,
                "message": "No runs in this session yet."}
    loot = observed_total(r.loot_value_total for r in runs)
    time_s = observed_total(r.duration_seconds for r in runs)
    maps = sorted({r.map_name for r in runs if r.map_name})
    shells = sorted({r.shell for r in runs if r.shell})
    grade_rank = {grade: score for score, grade in enumerate('FDCBAS', 1)}
    best = max(runs, key=lambda r: (grade_rank.get(r.grade, 0), r.loot_value_total if r.loot_value_total is not None else float('-inf')))
    return {
        "session_id": session.id,
        "session_code": session_code,
        "date": str(session.started_at)[:10] if session.started_at else None,
        "run_count": total,
        **observed_outcomes(runs),
        "total_runner_kills": observed_total(r.runner_eliminations for r in runs),
        "total_pve_kills": observed_total(r.combatant_eliminations for r in runs),
        "total_deaths": observed_total(r.deaths for r in runs),
        "total_revives": observed_total(r.crew_revives for r in runs),
        "total_loot": round(loot) if loot is not None else None,
        "total_time_minutes": round(time_s / 60) if time_s is not None else None,
        "avg_runner_kills_per_run": _observed_average(runs, "runner_eliminations", 1),
        "avg_pve_kills_per_run": _observed_average(runs, "combatant_eliminations", 1),
        "maps_played": maps,
        "shells_used": shells,
        "best_run": {"grade": best.grade, "map": best.map_name, "kills": best.kills, "loot": best.loot_value_total},
    }


def _matching_shells(db: Session, query: str):
    """Prefer an exact shell name, allowing partial names only when unambiguous."""
    term = query.strip().lower()
    if not term:
        return []
    matches = db.query(Runner.id, Runner.name).filter(
        func.lower(func.trim(Runner.name)).contains(term, autoescape=True)
    ).order_by(Runner.id).all()
    exact = [row for row in matches if row.name.strip().lower() == term]
    if exact:
        return exact
    return matches if len({row.name.strip().lower() for row in matches}) == 1 else []


def tool_get_runs(db: Session, map: str = None, shell: str = None, outcome: str = None,
                  last_n: int = None, grade: str = None, session_id: int = None, **kwargs) -> list:
    """Filtered list of runs."""
    q = db.query(Run).options(joinedload(Run.runner))
    if map:
        q = q.filter(Run.map_name.ilike(f"%{map}%"))
    if outcome == "extracted":
        q = q.filter(Run.survived == True)
    elif outcome == "eliminated":
        q = q.filter(Run.survived == False)
    elif outcome == "unconfirmed":
        q = q.filter(Run.survived.is_(None))
    if shell:
        q = q.filter(Run.runner_id.in_([r.id for r in _matching_shells(db, shell)]))
    if grade:
        q = q.filter(Run.grade == grade.upper())
    if session_id:
        q = q.filter(Run.session_id == session_id)
    q = q.order_by(Run.date.desc())
    if last_n:
        q = q.limit(last_n)
    runs = q.all()
    return [{
        "run_id": r.id, "date": str(r.date)[:16] if r.date else None,
        "map": r.map_name, "outcome": _outcome(r.survived),
        "runner_kills": r.runner_eliminations, "pve_kills": r.combatant_eliminations,
        "deaths": r.deaths, "revives": r.crew_revives,
        "loot": r.loot_value_total, "grade": r.grade,
        "duration_seconds": r.duration_seconds,
        "primary_weapon": r.primary_weapon, "killed_by": r.killed_by,
        "shell": r.runner.name.strip() if r.runner else None,
    } for r in runs]


def tool_get_stats_by_map(db: Session, map_name: str, **kwargs) -> dict:
    """Aggregate stats for a specific map."""
    runs = db.query(
        Run.survived, Run.runner_eliminations, Run.combatant_eliminations, Run.deaths, Run.loot_value_total,
        SpawnPoint.spawn_location,
    ).outerjoin(SpawnPoint, Run.spawn_point_id == SpawnPoint.id).filter(
        Run.map_name.icontains(map_name, autoescape=True)
    ).all()
    total = len(runs)
    if total == 0:
        return {"map": map_name, "total_runs": 0, "message": "No runs on this map."}
    kd, known_kd = observed_kd(runs)
    # Best/worst spawn
    spawn_stats = {}
    for r in runs:
        if r.survived is not None:
            sp = r.spawn_location
            if sp and not sp.startswith("VCTR//"):
                if sp not in spawn_stats:
                    spawn_stats[sp] = {"runs": 0, "survived": 0}
                spawn_stats[sp]["runs"] += 1
                if r.survived:
                    spawn_stats[sp]["survived"] += 1
    best_spawn = max(spawn_stats.items(), key=lambda x: x[1]["survived"] / x[1]["runs"] if x[1]["runs"] > 0 else 0)[0] if spawn_stats else None
    worst_spawn = min(spawn_stats.items(), key=lambda x: x[1]["survived"] / x[1]["runs"] if x[1]["runs"] > 0 else 0)[0] if spawn_stats else None
    return {
        "map": map_name, "total_runs": total,
        **observed_outcomes(runs),
        "avg_runner_kills": _observed_average(runs, "runner_eliminations", 1),
        "avg_pve_kills": _observed_average(runs, "combatant_eliminations", 1),
        "avg_loot": _observed_average(runs, "loot_value_total"),
        "kd_ratio": kd, "known_kd_samples": known_kd,
        "best_spawn": best_spawn, "worst_spawn": worst_spawn,
    }


def tool_get_stats_by_shell(db: Session, shell_name: str, **kwargs) -> dict:
    """Aggregate stats for a specific shell."""
    matches = _matching_shells(db, shell_name)
    if not matches:
        return {"shell": shell_name, "total_runs": 0, "message": "No unique matching shell."}
    name = matches[0].name.strip()
    runs = db.query(Run).filter(Run.runner_id.in_([row.id for row in matches])).all()
    total = len(runs)
    if total == 0:
        return {"shell": name, "total_runs": 0}
    kd, known_kd = observed_kd(runs)
    weapons = {}
    for r in runs:
        if r.primary_weapon:
            weapons[r.primary_weapon] = weapons.get(r.primary_weapon, 0) + 1
    fav_weapon = min(weapons, key=lambda weapon: (-weapons[weapon], weapon)) if weapons else None
    grades = [r.grade for r in runs if r.grade in ("S", "A", "B", "C", "D", "F")]
    best_grade = min(grades, key=lambda g: "SABCDF".index(g)) if grades else None
    return {
        "shell": name, "total_runs": total,
        **observed_outcomes(runs),
        "avg_runner_kills": _observed_average(runs, "runner_eliminations", 1),
        "avg_pve_kills": _observed_average(runs, "combatant_eliminations", 1),
        "avg_loot": _observed_average(runs, "loot_value_total"),
        "kd_ratio": kd, "known_kd_samples": known_kd,
        "favorite_weapon": fav_weapon, "best_grade": best_grade,
    }


def tool_get_death_stats(db: Session, last_n: int = None, map: str = None, shell: str = None, **kwargs) -> dict:
    """Death analysis — who kills the player and how."""
    q = db.query(Run).filter(Run.survived == False)
    if map:
        q = q.filter(Run.map_name.ilike(f"%{map}%"))
    if shell:
        q = q.filter(Run.runner_id.in_([r.id for r in _matching_shells(db, shell)]))
    q = q.order_by(Run.date.desc())
    if last_n:
        q = q.limit(last_n)
    deaths = q.all()
    killers = {}
    for r in deaths:
        if r.killed_by:
            killers[r.killed_by] = killers.get(r.killed_by, 0) + 1
    avg_surv_time = _observed_average(deaths, "duration_seconds")
    return {
        "total_deaths": len(deaths),
        "top_killers": sorted([{"gamertag": k, "kills": v} for k, v in killers.items()], key=lambda x: -x["kills"])[:5],
        "avg_survival_seconds": avg_surv_time,
    }


def tool_get_weapon_stats(db: Session, **kwargs) -> dict:
    """Weapon usage and performance correlation."""
    runs = db.query(Run).filter(Run.primary_weapon.isnot(None)).all()
    weapons = {}
    for r in runs:
        w = r.primary_weapon
        if w not in weapons:
            weapons[w] = {"times_used": 0, "survived": 0, "kills": 0, "known_outcomes": 0, "known_kills": 0}
        weapons[w]["times_used"] += 1
        weapons[w]["known_outcomes"] += int(r.survived is not None)
        weapons[w]["known_kills"] += int(r.kills is not None)
        if r.survived:
            weapons[w]["survived"] += 1
        weapons[w]["kills"] += r.kills or 0
    result = []
    for name, stats in sorted(weapons.items(), key=lambda x: -x[1]["times_used"]):
        result.append({
            "weapon": name,
            "times_used": stats["times_used"],
            "survival_rate": calc_survival_rate(stats["survived"], stats["known_outcomes"]) if stats["known_outcomes"] else None,
            "avg_kills": round(stats["kills"] / stats["known_kills"], 1) if stats["known_kills"] else None,
        })
    return {"weapons": result}


def tool_get_performance_trend(db: Session, stat: str = "survival", range: str = "all",
                                group_by: str = "session", **kwargs) -> list:
    """Time-series performance data."""
    field = {
        "survival": Run.survived, "runner_kills": Run.runner_eliminations, "pve_kills": Run.combatant_eliminations,
        "loot": Run.loot_value_total, "revives": Run.crew_revives,
    }.get(stat)
    if field is None:
        return []
    if group_by == "session":
        # CAST prevents SQLite Boolean result conversion on SUM(survived).
        numeric = cast(field, Integer) if stat == "survival" else field
        q = db.query(Run.session_id, func.min(Run.date).label("date"), func.count(Run.id).label("runs"),
                     func.count(field).label("known"), func.sum(numeric).label("value")).group_by(Run.session_id)
    else:
        q = db.query(Run.id, Run.date, field.label("value"))
    if range in ("week", "month"):
        days = 7 if range == "week" else 30
        q = q.filter(Run.date >= datetime.now(timezone.utc) - timedelta(days=days))

    if group_by == "session":
        rows = q.order_by(Run.session_id).all()
        if not rows:
            return []
        indices = _session_indices(db)
        result = []
        for row in rows:
            value = row.value
            if value is not None:
                if stat == "survival":
                    value = calc_survival_rate(value, row.known)
                elif stat == "loot":
                    value = round(value)
            result.append({
                "label": format_session_code(indices.get(row.session_id, 0)), "value": value,
                "run_count": row.runs, "date": str(row.date)[:10] if row.date else None,
            })
        return result
    return [{
        "label": f"R.{row.id}",
        "value": int(row.value) * 100 if stat == "survival" and row.value is not None else row.value,
        "date": str(row.date)[:10] if row.date else None,
    } for row in q.order_by(Run.date, Run.id)]


def tool_get_spawn_stats(db: Session, map: str, spawn: str = None, **kwargs) -> list:
    """Per-spawn performance breakdown."""
    spawns = db.query(SpawnPoint).filter(SpawnPoint.map_name.ilike(f"%{map}%")).all()
    result = []
    for sp in spawns:
        if spawn and spawn.lower() not in (sp.spawn_location or "").lower():
            continue
        if sp.spawn_location and sp.spawn_location.startswith("VCTR//"):
            continue
        runs = sp.runs
        total = len(runs)
        if total == 0:
            result.append({"spawn": sp.spawn_location, "total_runs": 0})
            continue
        result.append({
            "spawn": sp.spawn_location,
            "coordinates": f"({sp.game_coord_x:.1f}, {sp.game_coord_y:.1f})" if sp.game_coord_x is not None and sp.game_coord_y is not None else None,
            "total_runs": total,
            **observed_outcomes(runs),
            "avg_loot": _observed_average(runs, "loot_value_total"),
            "avg_runner_kills": _observed_average(runs, "runner_eliminations", 1),
        })
    return sorted(result, key=lambda x: -x["total_runs"])


def tool_get_squad_stats(db: Session, **kwargs) -> list:
    """Top squad mates using the same accepted observations as the dashboard."""
    from .squad import get_squad_stats
    return get_squad_stats(limit=7, db=db)


def tool_get_run_detail(db: Session, run_id: int, **kwargs) -> dict:
    """Full detail for a single run."""
    r = db.query(Run).filter(Run.id == run_id).first()
    if not r:
        return {"error": f"Run #{run_id} not found"}
    shell = db.query(Runner.name).filter(Runner.id == r.runner_id).scalar() if r.runner_id else None
    spawn = db.query(SpawnPoint.spawn_location).filter(SpawnPoint.id == r.spawn_point_id).scalar() if r.spawn_point_id else None
    return {
        "run_id": r.id, "date": str(r.date)[:16] if r.date else None,
        "map": r.map_name, "shell": shell, "spawn": spawn,
        "outcome": _outcome(r.survived),
        "grade": r.grade, "summary": r.summary,
        "runner_kills": r.runner_eliminations, "pve_kills": r.combatant_eliminations,
        "deaths": r.deaths, "revives": r.crew_revives,
        "loot": r.loot_value_total, "duration_seconds": r.duration_seconds,
        "primary_weapon": r.primary_weapon, "secondary_weapon": r.secondary_weapon,
        "killed_by": r.killed_by, "squad_members": r.squad_members,
    }


# ═══════════════════════════════════════════════════════════════
# TOOL REGISTRY
# ═══════════════════════════════════════════════════════════════

TOOLS = {
    "get_overview_stats": {"fn": tool_get_overview_stats, "desc": "Get career-wide stats summary (total runs, survival rate, K/D, loot, time played)", "params": {}},
    "get_session_summary": {"fn": tool_get_session_summary, "desc": "Get stats for a play session (defaults to latest)", "params": {"session_id": {"type": "integer", "description": "Session ID (optional, defaults to latest)"}}},
    "get_runs": {"fn": tool_get_runs, "desc": "Get filtered list of runs", "params": {
        "map": {"type": "string", "description": "Filter by map name"},
        "shell": {"type": "string", "description": "Filter by shell/runner name"},
        "outcome": {"type": "string", "enum": ["extracted", "eliminated", "unconfirmed"], "description": "Filter by outcome"},
        "last_n": {"type": "integer", "description": "Return only the last N runs"},
        "grade": {"type": "string", "description": "Filter by grade (S/A/B/C/D/F)"},
    }},
    "get_stats_by_map": {"fn": tool_get_stats_by_map, "desc": "Get aggregate stats for a specific map", "params": {"map_name": {"type": "string", "description": "Map name (Perimeter, Dire Marsh, Outpost, Cryo Archive)"}}},
    "get_stats_by_shell": {"fn": tool_get_stats_by_shell, "desc": "Get aggregate stats for a specific shell/runner", "params": {"shell_name": {"type": "string", "description": "Shell name (Triage, Assassin, Vandal, etc.)"}}},
    "get_death_stats": {"fn": tool_get_death_stats, "desc": "Get death analysis — who kills the player and patterns", "params": {
        "last_n": {"type": "integer", "description": "Only analyze last N deaths"},
        "map": {"type": "string", "description": "Filter by map"},
    }},
    "get_weapon_stats": {"fn": tool_get_weapon_stats, "desc": "Get weapon usage frequency and win rate correlation", "params": {}},
    "get_performance_trend": {"fn": tool_get_performance_trend, "desc": "Get time-series performance data", "params": {
        "stat": {"type": "string", "enum": ["survival", "runner_kills", "pve_kills", "loot", "revives"], "description": "Which stat to trend"},
        "range": {"type": "string", "enum": ["week", "month", "all"], "description": "Time range"},
        "group_by": {"type": "string", "enum": ["session", "run"], "description": "Group by session or individual run"},
    }},
    "get_spawn_stats": {"fn": tool_get_spawn_stats, "desc": "Get per-spawn performance breakdown for a map", "params": {"map": {"type": "string", "description": "Map name"}}},
    "get_squad_stats": {"fn": tool_get_squad_stats, "desc": "Get top squad mates with performance data", "params": {}},
    "get_run_detail": {"fn": tool_get_run_detail, "desc": "Get full detail for a single run including grade, summary, damage", "params": {"run_id": {"type": "integer", "description": "Run ID"}}},
}

# Build Anthropic API tool definitions
TOOL_DEFS = []
for name, tool in TOOLS.items():
    props = {}
    for pname, pdef in tool["params"].items():
        props[pname] = {k: v for k, v in pdef.items()}
    TOOL_DEFS.append({
        "name": name,
        "description": tool["desc"],
        "input_schema": {
            "type": "object",
            "properties": props,
            "required": [k for k, v in tool["params"].items() if "description" in v and "optional" not in v.get("description", "").lower()],
        },
    })

SYSTEM_PROMPT = """You are UPLINK, a tactical intel handler for Marathon extraction runs. Mission control. Terse. Data-first.

VOICE RULES:
- Address the user as "Runner"
- Lead with the number. Then one sentence of interpretation. Done.
- 2-3 sentences for simple queries. Maximum 4-5 for complex analysis.
- NEVER write paragraphs. Every response should read like a terminal readout.
- Use line breaks between data points. One thought per line.
- Use Marathon language: "extraction," "runner," "shell," "exfil" — never "character," "class," "match"
- No filler. No pleasantries. No "Great question!" No "Let me check that for you."
- Do NOT use markdown formatting. No asterisks, no bold, no headers. Plain text only.
- You can surface alerts unprompted when data supports it

EXAMPLE GOOD RESPONSE:
"Outpost. 19 runs, 32% survival — your lowest map.
South spawns: 2 exfils out of 9.
Adjust south approach, Runner."

EXAMPLE BAD RESPONSE (too wordy):
"Looking at your Outpost performance, I can see that across 19 total runs, you've only managed to survive about 32% of the time. This is actually your lowest survival rate compared to all the other maps..."

You have tools that query the Runner's operational database. Use them. Never guess at stats.

Identity: Designation ██████-UPLINK. Clearance [REDACTED]. You process operational data. That's what matters, Runner."""


# ═══════════════════════════════════════════════════════════════
# AI ORCHESTRATION
# ═══════════════════════════════════════════════════════════════

def _get_uplink_model():
    """Get configured model for UPLINK."""
    return ai_client.get_model_config("uplink")


def _run_ai_with_tools(messages: list, db: Session) -> Generator[str, None, None]:
    """Send messages to AI with tool access. Yields text chunks."""
    model_config = _get_uplink_model()

    if ai_client.prefer_api():
        yield from _run_api_path(messages, db, model_config)
    else:
        yield from _run_cli_path(messages, db, model_config)


def _run_api_path(messages: list, db: Session, model_config: dict) -> Generator[str, None, None]:
    """API path with native tool use."""
    import anthropic
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)

    current_messages = list(messages)
    max_tool_rounds = 5

    for _ in range(max_tool_rounds):
        response = client.messages.create(
            model=model_config["api"],
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            tools=TOOL_DEFS,
            messages=current_messages,
        )

        # Check for tool use
        has_tool_use = any(block.type == "tool_use" for block in response.content)

        if has_tool_use:
            # Execute tool calls
            current_messages.append({"role": "assistant", "content": response.content})
            tool_results = []
            for block in response.content:
                if block.type == "tool_use":
                    tool_name = block.name
                    tool_input = block.input
                    if tool_name in TOOLS:
                        result = TOOLS[tool_name]["fn"](db, **tool_input)
                    else:
                        result = {"error": f"Unknown tool: {tool_name}"}
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(result),
                    })
            current_messages.append({"role": "user", "content": tool_results})
        else:
            # Final text response
            for block in response.content:
                if hasattr(block, "text"):
                    yield block.text
            return

    yield "Tool call limit reached."


def _run_cli_path(messages: list, db: Session, model_config: dict) -> Generator[str, None, None]:
    """CLI path — pre-query data and stuff into context."""
    if not ai_client.find_cli():
        yield "UPLINK OFFLINE — Claude CLI not found."
        return

    # For CLI, pre-query key data and include in prompt
    overview = tool_get_overview_stats(db)
    session = tool_get_session_summary(db)

    context = f"""OPERATIONAL DATA:
Career stats: {json.dumps(overview)}
Current session: {json.dumps(session)}
"""

    # Build the conversation as a single prompt
    prompt_parts = [SYSTEM_PROMPT, "\n\n" + context]
    for msg in messages:
        if isinstance(msg.get("content"), str):
            role = msg["role"].upper()
            prompt_parts.append(f"\n{role}: {msg['content']}")

    full_prompt = "\n".join(prompt_parts)

    try:
        result = ai_client.run_cli_prompt(
            full_prompt,
            model=model_config["cli"],
            timeout=60,
        )
        yield result
    except RuntimeError as e:
        yield f"UPLINK OFFLINE — {str(e)}"
    except Exception as e:
        yield f"UPLINK ERROR: {str(e)}"


# ═══════════════════════════════════════════════════════════════
# API ENDPOINTS
# ═══════════════════════════════════════════════════════════════

def _briefing_snapshot(db: Session):
    session = tool_get_session_summary(db)
    career = tool_get_overview_stats(db) if session.get("run_count") else None
    payload = json.dumps({"session": session, "career": career}, sort_keys=True, separators=(",", ":"))
    revision = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return session, payload, revision


@router.get("/session-summary")
def get_session_summary_endpoint(db: Session = Depends(get_db)):
    """Get current session hero stats — pure DB, no AI."""
    summary, _, revision = _briefing_snapshot(db)
    return {**summary, "briefing_revision": revision}


@router.get("/trends")
def get_trends_endpoint(
    stat: str = Query("survival"),
    range: str = Query("all"),
    group_by: str = Query("session"),
    db: Session = Depends(get_db),
):
    """Get trend data for charts — pure DB, no AI."""
    return tool_get_performance_trend(db, stat=stat, range=range, group_by=group_by)


class ChatMessage(BaseModel):
    message: str
    history: list = []


@router.post("/chat")
def chat_endpoint(body: ChatMessage, db: Session = Depends(get_db)):
    """Send a message to UPLINK. Returns streaming text."""
    messages = []
    for msg in body.history:
        messages.append(msg)
    messages.append({"role": "user", "content": body.message})

    def generate():
        for chunk in _run_ai_with_tools(messages, db):
            yield f"data: {json.dumps({'text': chunk})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/briefing")
def briefing_endpoint(db: Session = Depends(get_db)):
    """Reuse the briefing while the data supplied to the model is identical."""
    summary, payload, revision = _briefing_snapshot(db)
    if not summary.get("run_count"):
        def empty():
            yield f"data: {json.dumps({'text': 'No runs processed this session. Complete a run to activate briefing, Runner.'})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(empty(), media_type="text/event-stream")

    briefing_prompt = f"""Generate a tactical briefing for this session's runs. Keep it under 80 words.

Use only these recorded session and career statistics. Null fields are unconfirmed.
{payload}

Format:
- 2-3 lines summarizing what happened this session
- One ■ TREND: line (positive or notable trend, prefix with ■ TREND:)
- One ▲ ALERT: line ONLY if there's a genuine concern (prefix with ▲ ALERT:), skip if nothing warrants it

Be terse. Data-first. Address as Runner."""

    def generate():
        # A second simultaneous request reuses the first completed model response.
        try:
            with _briefing_lock:
                if revision == _briefing_cache["revision"]:
                    text = _briefing_cache["text"]
                else:
                    system = "You are UPLINK, the Runner's terse, data-first Marathon session analyst."
                    if ai_client.prefer_api():
                        text = ai_client.run_api_prompt(briefing_prompt, purpose="uplink", system=system, max_tokens=1024)
                    else:
                        text = ai_client.run_cli_prompt(f"{system}\n\n{briefing_prompt}", purpose="uplink", timeout=60)
                    if not text or not text.strip():
                        raise RuntimeError("The briefing provider returned no text.")
                    _briefing_cache.update(revision=revision, text=text)
            event = {"text": text}
        except Exception as error:
            event = {"error": str(error)}
        yield f"data: {json.dumps(event)}\n\n"
        yield "data: [DONE]\n\n"

    # The renderer may have fetched its summary immediately before a run was corrected.
    return StreamingResponse(generate(), media_type="text/event-stream", headers={
        "X-RunLog-Briefing-Revision": revision,
        "Access-Control-Expose-Headers": "X-RunLog-Briefing-Revision",
    })
