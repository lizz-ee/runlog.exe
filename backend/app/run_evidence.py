"""Persist extraction evidence and keep explicit user corrections authoritative."""

from copy import deepcopy


CORE_FIELDS = (
    "survived", "combatant_eliminations", "runner_eliminations", "deaths",
    "crew_revives", "loot_value_total", "duration_seconds",
)
REPORT_INPUT_FIELDS = set(CORE_FIELDS) | {
    "kills", "map_name", "map_variant", "runner_id", "squad_size",
    "primary_weapon", "secondary_weapon", "killed_by", "killed_by_weapon",
}
ANALYSIS_FIELDS = {
    "runner_id", "loadout_id", "map_name", "map_variant", "survived", "kills",
    "combatant_eliminations", "runner_eliminations", "deaths", "assists",
    "crew_revives", "loot_extracted", "loot_value_total", "duration_seconds",
    "squad_size", "squad_members", "primary_weapon", "secondary_weapon",
    "killed_by", "killed_by_damage", "killed_by_weapon", "damage_contributors",
    "starting_loadout_value", "player_level", "vault_value", "player_gamertag",
    "notes", "grade", "summary", "is_ranked", "spawn_point_id", "game_id",
    "profile_version", "capture_mode",
}


def supports_map_variant(map_name: str | None) -> bool:
    return (map_name or "").casefold() == "dire marsh"


def _clear_inapplicable_variant(run, evidence: dict) -> None:
    if supports_map_variant(run.map_name):
        return
    run.map_variant = None
    overrides = dict(run.field_overrides or {})
    if overrides.get("map_variant") is not None:
        del overrides["map_variant"]
        run.field_overrides = overrides
    if "map_variant" not in overrides:
        evidence.pop("map_variant", None)


def _terminal_deaths(survived: bool | None) -> int | None:
    return None if survived is None else int(not survived)


def refresh_review_status(run) -> None:
    evidence = run.field_evidence or {}
    run.needs_review = any(
        getattr(run, field, None) is None
        and evidence.get(field, {}).get("status") != "unsupported"
        for field in CORE_FIELDS
    ) or any(item.get("status") in ("conflict", "uncertain") for item in evidence.values() if isinstance(item, dict))


def apply_analysis_to_run(run, analysis: dict) -> None:
    """Apply recognized fields while retaining corrections, including explicit null."""
    overrides = run.field_overrides or {}
    if "survived" in overrides and "deaths" not in overrides:
        overrides = {**overrides, "deaths": _terminal_deaths(overrides["survived"])}
    if supports_map_variant(overrides.get("map_name")) and "map_name" in analysis and not supports_map_variant(analysis["map_name"]):
        # A read from a different map cannot confirm a variant for the corrected map.
        overrides = {**overrides, "map_variant": run.map_variant}
    rejected_report_inputs = any(
        field in overrides and field in analysis and overrides[field] != analysis[field]
        for field in REPORT_INPUT_FIELDS
    )
    changed_report_inputs = any(
        field in analysis and field not in overrides and getattr(run, field, None) != analysis[field]
        for field in REPORT_INPUT_FIELDS
    )
    for field in ANALYSIS_FIELDS.intersection(analysis):
        if field not in overrides:
            setattr(run, field, analysis[field])
    evidence = deepcopy(run.field_evidence or {})
    for field, item in (analysis.get("field_evidence") or {}).items():
        if field == "shell_name" and "runner_id" in overrides:
            # Older manual corrections pinned only the relationship.
            evidence.setdefault(field, {}).update(status="corrected", value=run.shell_name,
                                                   confidence=1.0, method="human")
            continue
        if field not in overrides and isinstance(item, dict):
            evidence[field] = deepcopy(item)
    for field, value in overrides.items():
        if field in ANALYSIS_FIELDS:
            setattr(run, field, value)
    if {"combatant_eliminations", "runner_eliminations"}.intersection(set(overrides) | set(analysis)) and "kills" not in overrides:
        components = (run.combatant_eliminations, run.runner_eliminations)
        run.kills = sum(components) if all(value is not None for value in components) else None
    for field in ("grade", "summary"):
        if field not in overrides and (rejected_report_inputs or (changed_report_inputs and field not in analysis)):
            setattr(run, field, None)
            evidence.pop(field, None)
    _clear_inapplicable_variant(run, evidence)
    run.field_evidence = evidence
    refresh_review_status(run)
    run.needs_review = run.needs_review or bool(analysis.get("needs_review"))


def apply_run_corrections(run, values: dict) -> None:
    """Record only submitted fields as corrections, retaining their source evidence."""
    values = dict(values)
    invalidate_report = bool(REPORT_INPUT_FIELDS.intersection(values))
    overrides = dict(run.field_overrides or {})
    evidence = deepcopy(run.field_evidence or {})
    for field, value in values.items():
        setattr(run, field, value)
        if field not in ANALYSIS_FIELDS:
            continue
        overrides[field] = value
        item = evidence.setdefault(field, {})
        item.update(status="corrected", value=value, confidence=1.0, method="human")
    if "runner_id" in values:
        evidence.setdefault("shell_name", {}).update(status="corrected", value=run.shell_name,
                                                      confidence=1.0, method="human")
    if "survived" in values and "deaths" not in overrides:
        run.deaths = _terminal_deaths(run.survived)
        evidence["deaths"] = {**evidence["survived"], "value": run.deaths,
                              "status": "derived" if run.deaths is not None else "unknown",
                              "method": "terminal_outcome"}
        if run.deaths is None:
            evidence["deaths"]["confidence"] = None
    if invalidate_report:
        for field in ("grade", "summary"):
            if field not in overrides:
                setattr(run, field, None)
                evidence.pop(field, None)
    # Total kills remains unknown until both component counts are available.
    if {"combatant_eliminations", "runner_eliminations"}.intersection(values):
        components = (run.combatant_eliminations, run.runner_eliminations)
        if "kills" not in values:
            run.kills = sum(components) if all(v is not None for v in components) else None
            overrides.pop("kills", None)
    run.field_overrides = overrides
    _clear_inapplicable_variant(run, evidence)
    run.field_evidence = evidence
    refresh_review_status(run)
