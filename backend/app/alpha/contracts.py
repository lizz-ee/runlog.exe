"""Typed boundaries for model-generated extraction and narrative results."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model


class ModelResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ExtractedItem(ModelResult):
    name: str = Field(max_length=200)
    value: float | None = Field(default=None, ge=0)


class Contributor(ModelResult):
    name: str = Field(max_length=200)
    damage: float | None = Field(default=None, ge=0)
    finished: bool | None = None


class ExtractionResponse(ModelResult):
    survived: bool | None = None
    kills: int | None = Field(default=None, ge=0)
    combatant_eliminations: int | None = Field(default=None, ge=0)
    runner_eliminations: int | None = Field(default=None, ge=0)
    deaths: int | None = Field(default=None, ge=0)
    assists: int | None = Field(default=None, ge=0)
    crew_revives: int | None = Field(default=None, ge=0)
    duration_seconds: int | None = Field(default=None, ge=0)
    loot_value_total: float | None = None
    map_name: str | None = Field(default=None, max_length=100)
    map_variant: Literal["Day", "Night"] | None = None
    shell_name: str | None = Field(default=None, max_length=100)
    runner_name: str | None = Field(default=None, max_length=100)
    is_ranked: bool | None = None
    crew_size: Literal["Solo", "Duo", "Trio"] | None = None
    squad_size: int | None = Field(default=None, ge=1, le=3)
    player_gamertag: str | None = Field(default=None, max_length=100)
    squad_members: list[str] | None = None
    primary_weapon: str | None = Field(default=None, max_length=100)
    secondary_weapon: str | None = Field(default=None, max_length=100)
    killed_by: str | None = Field(default=None, max_length=100)
    killed_by_weapon: str | None = Field(default=None, max_length=100)
    killed_by_damage: int | None = Field(default=None, ge=0)
    damage_contributors: list[Contributor] | None = None
    spawn_coordinates: list[float] | None = Field(default=None, min_length=2, max_length=2)
    loadout_value: float | None = Field(default=None, ge=0)
    starting_loadout_value: float | None = Field(default=None, ge=0)
    vault_value: float | None = Field(default=None, ge=0)
    bullet_balance: float | None = Field(default=None, ge=0)
    player_level: int | None = Field(default=None, ge=0)
    items_collected: int | None = Field(default=None, ge=0)
    items_auto_vaulted: int | None = Field(default=None, ge=0)
    loot_extracted: list[ExtractedItem] | None = None
    stats_tab_found: bool | None = None
    stats_tab_needs_more_frames: bool | None = None
    loadout_tab_found: bool | None = None
    loading_screen_found: bool | None = None
    raw_text: str | None = None
    confidence: Literal["high", "medium", "low"] | None = None


class HighlightEvent(ModelResult):
    timestamp_seconds: float = Field(ge=0)
    duration_seconds: float = Field(gt=0)
    type: Literal["pvp_kill", "combat", "death", "revive", "close_call", "extraction", "loot", "funny"]
    description: str


class NarrativeResponse(ModelResult):
    grade: Literal["S", "A", "B", "C", "D", "F"] | None = None
    summary: str | None = None
    highlights: list[HighlightEvent] = Field(default_factory=list)


def extraction_schema(fields=None):
    """Use one field definition for full API extraction and targeted corrections."""
    if fields is None:
        return ExtractionResponse
    unknown = set(fields) - ExtractionResponse.model_fields.keys()
    if unknown:
        raise ValueError("Unsupported extraction fields: " + ", ".join(sorted(unknown)))
    return create_model("TargetedExtraction", __base__=ModelResult, **{
        name: (ExtractionResponse.model_fields[name].annotation, ExtractionResponse.model_fields[name])
        for name in fields})


def validate_extraction(data: dict, fields=None, *, profile=None, origin="cloud") -> dict:
    """Validate external results; trusted local metadata remains attached when requested."""
    if origin not in {"cloud", "local"}:
        raise ValueError("Extraction origin must be cloud or local")
    schema = extraction_schema(fields)
    supplied = data if origin == "cloud" else {name: value for name, value in data.items() if name in schema.model_fields}
    validated = schema.model_validate(supplied, strict=True).model_dump(exclude_unset=True)
    if profile is not None:
        for field, key in (("map_name", "maps"), ("shell_name", "shells"), ("runner_name", "shells")):
            if validated.get(field) is not None:
                value = validated[field].strip().casefold()
                validated[field] = next((name for name in profile.get(key, []) if name.casefold() == value), None)
        if fields is None and validated.get("shell_name") is None and validated.get("runner_name"):
            validated["shell_name"] = validated["runner_name"]
    return {**data, **validated} if origin == "local" else validated
