from datetime import datetime
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


def normalize_map_name(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    from .game_profiles import get_game_profile
    return next((name for name in get_game_profile()["maps"] if name.casefold() == text.casefold()), text)


class LootItem(BaseModel):
    name: str = ""
    value: float = 0.0


class DamageContributor(BaseModel):
    name: str = ""
    damage: float = 0.0
    finished: bool = False


# --- Runner ---

class RunnerCreate(BaseModel):
    name: str
    icon: Optional[str] = None
    notes: Optional[str] = None

class RunnerUpdate(BaseModel):
    name: Optional[str] = None
    icon: Optional[str] = None
    notes: Optional[str] = None

class RunnerOut(BaseModel):
    id: int
    name: str
    icon: Optional[str]
    notes: Optional[str]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Weapon ---

class WeaponCreate(BaseModel):
    name: str
    weapon_type: Optional[str] = None
    notes: Optional[str] = None

class WeaponOut(BaseModel):
    id: int
    name: str
    weapon_type: Optional[str]
    notes: Optional[str]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Loadout ---

class LoadoutCreate(BaseModel):
    name: str
    runner_id: Optional[int] = None
    primary_weapon: Optional[str] = None
    secondary_weapon: Optional[str] = None
    mods: Optional[list[str]] = None
    gear: Optional[list[str]] = None
    notes: Optional[str] = None

class LoadoutUpdate(BaseModel):
    name: Optional[str] = None
    runner_id: Optional[int] = None
    primary_weapon: Optional[str] = None
    secondary_weapon: Optional[str] = None
    mods: Optional[list[str]] = None
    gear: Optional[list[str]] = None
    notes: Optional[str] = None

class LoadoutOut(BaseModel):
    id: int
    name: str
    runner_id: Optional[int]
    primary_weapon: Optional[str]
    secondary_weapon: Optional[str]
    mods: Optional[list[str]]
    gear: Optional[list[str]]
    notes: Optional[str]
    screenshot_path: Optional[str]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Run ---

class RunUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shell_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    runner_id: Optional[int] = Field(default=None, gt=0)
    loadout_id: Optional[int] = Field(default=None, gt=0)
    map_name: Optional[str] = Field(default=None, max_length=100)
    map_variant: Optional[Literal["Day", "Night"]] = None
    date: Optional[datetime] = None
    survived: Optional[bool] = None
    kills: Optional[int] = Field(default=None, ge=0)
    combatant_eliminations: Optional[int] = Field(default=None, ge=0)
    runner_eliminations: Optional[int] = Field(default=None, ge=0)
    deaths: Optional[int] = Field(default=None, ge=0)
    assists: Optional[int] = Field(default=None, ge=0)
    crew_revives: Optional[int] = Field(default=None, ge=0)
    loot_extracted: Optional[list[Any]] = None
    loot_value_total: Optional[float] = Field(default=None, allow_inf_nan=False)
    duration_seconds: Optional[int] = Field(default=None, ge=0)
    squad_size: Optional[int] = Field(default=None, ge=1, le=3)
    squad_members: Optional[list[str]] = None
    notes: Optional[str] = None
    viewed: Optional[bool] = None
    session_id: Optional[int] = None
    spawn_point_id: Optional[int] = Field(default=None, gt=0)
    primary_weapon: Optional[str] = Field(default=None, max_length=100)
    secondary_weapon: Optional[str] = Field(default=None, max_length=100)
    starting_loadout_value: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    player_level: Optional[int] = Field(default=None, ge=0)
    vault_value: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    player_gamertag: Optional[str] = Field(default=None, max_length=100)
    killed_by: Optional[str] = Field(default=None, max_length=100)
    killed_by_damage: Optional[int] = Field(default=None, ge=0)
    killed_by_weapon: Optional[str] = Field(default=None, max_length=100)
    grade: Optional[Literal["S", "A", "B", "C", "D", "F"]] = None
    summary: Optional[str] = None
    is_ranked: Optional[bool] = None

    @field_validator("map_name")
    @classmethod
    def normalize_map(cls, value):
        return normalize_map_name(value)

class RunCreate(RunUpdate):
    """New runs use the same field validation as explicit corrections."""


class RunOut(BaseModel):
    id: int
    runner_id: Optional[int]
    loadout_id: Optional[int]
    map_name: Optional[str]
    map_variant: Optional[Literal["Day", "Night"]] = None
    date: datetime
    survived: Optional[bool]
    kills: Optional[int]
    combatant_eliminations: Optional[int]
    runner_eliminations: Optional[int]
    deaths: Optional[int]
    assists: Optional[int]
    crew_revives: Optional[int]
    loot_extracted: Optional[list[Any]]
    loot_value_total: Optional[float] = Field(allow_inf_nan=False)
    duration_seconds: Optional[int]
    squad_size: Optional[int]
    squad_members: Optional[list[str]]
    screenshot_path: Optional[str]
    notes: Optional[str]
    session_id: Optional[int]
    spawn_location: Optional[str] = None
    primary_weapon: Optional[str] = None
    secondary_weapon: Optional[str] = None
    killed_by: Optional[str] = None
    killed_by_damage: Optional[int] = None
    killed_by_weapon: Optional[str] = None
    damage_contributors: Optional[list[Any]] = None
    starting_loadout_value: Optional[float] = None
    player_level: Optional[int] = None
    vault_value: Optional[float] = None
    grade: Optional[str] = None
    summary: Optional[str] = None
    shell_name: Optional[str] = None
    player_gamertag: Optional[str] = None
    recording_path: Optional[str] = None
    viewed: Optional[bool] = None
    is_favorite: Optional[bool] = None
    is_ranked: Optional[bool] = None
    game_id: str = "marathon"
    profile_version: Optional[str] = None
    capture_mode: Literal["video", "stats"] = "video"
    capture_source: Optional[str] = None
    field_evidence: Optional[dict[str, Any]] = None
    field_overrides: Optional[dict[str, Any]] = None
    needs_review: bool = False
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PaginatedRunsResponse(BaseModel):
    items: list[RunOut]
    total: int
    maps: list[str]


# --- Session ---

class SessionCreate(BaseModel):
    notes: Optional[str] = None

class SessionOut(BaseModel):
    id: int
    started_at: datetime
    ended_at: Optional[datetime]
    notes: Optional[str]
    runs: list[RunOut] = []

    model_config = ConfigDict(from_attributes=True)


# --- Spawn Point ---

class SpawnPointCreate(BaseModel):
    run_id: Optional[int] = Field(default=None, gt=0)
    map_name: str = Field(min_length=1, max_length=100)
    spawn_location: Optional[str] = Field(default=None, max_length=200)
    x: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    y: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    notes: Optional[str] = None

    @field_validator("map_name")
    @classmethod
    def normalize_map(cls, value):
        normalized = normalize_map_name(value)
        if normalized is None:
            raise ValueError("Map name cannot be empty")
        return normalized

class SpawnPointOut(BaseModel):
    id: int
    run_id: Optional[int]
    map_name: str
    spawn_location: Optional[str]
    x: Optional[float]
    y: Optional[float]
    game_coord_x: Optional[float] = None
    game_coord_y: Optional[float] = None
    screenshot_path: Optional[str]
    notes: Optional[str]
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)

class ParsedSpawnScreenshot(BaseModel):
    map_name: Optional[str] = None
    spawn_location: Optional[str] = None
    landmarks_visible: Optional[list[str]] = None
    raw_text: Optional[str] = None
    confidence: Optional[str] = None


# --- Screenshot Parse Result ---

class ParsedScreenshot(BaseModel):
    survived: Optional[bool] = None
    kills: Optional[int] = None
    combatant_eliminations: Optional[int] = None
    runner_eliminations: Optional[int] = None
    deaths: Optional[int] = None
    crew_revives: Optional[int] = Field(default=None, ge=0)
    assists: Optional[int] = None
    map_name: Optional[str] = None
    map_variant: Optional[Literal["Day", "Night"]] = None
    duration_seconds: Optional[int] = None
    loot_extracted: Optional[list[Any]] = None
    loot_value_total: Optional[float] = Field(default=None, allow_inf_nan=False)
    runner_name: Optional[str] = None
    primary_weapon: Optional[str] = None
    secondary_weapon: Optional[str] = None
    items_collected: Optional[int] = None
    items_auto_vaulted: Optional[int] = None
    bullet_balance: Optional[float] = None
    raw_text: Optional[str] = None
    confidence: Optional[str] = None


# --- Stats ---

class MapTime(BaseModel):
    map_name: str
    total_seconds: int = 0

class OverviewStats(BaseModel):
    total_runs: int = 0
    known_loot: int = 0
    known_time: int = 0
    known_pve_kills: int = 0
    known_runner_kills: int = 0
    known_deaths: int = 0
    known_revives: int = 0
    total_survived: int = 0
    survival_rate: float = 0.0
    total_kills: int = 0
    total_pve_kills: int = 0
    total_pvp_kills: int = 0
    total_deaths: int = 0
    total_assists: int = 0
    total_revives: int = 0
    kd_ratio: float = 0.0
    known_kd_samples: int = 0
    total_loot_value: float = 0.0
    avg_kills_per_run: float = 0.0
    avg_loot_per_run: float = 0.0
    best_loot: Optional[float] = None
    worst_loot: Optional[float] = None
    longest_run: Optional[int] = None
    shortest_run: Optional[int] = None
    known_outcomes: int = 0
    favorite_map: Optional[str] = None
    favorite_runner: Optional[str] = None
    favorite_shell: Optional[str] = None
    favorite_weapon: Optional[str] = None
    favorite_squad_mate: Optional[str] = None
    favorite_squad_mate_runs: int = 0
    total_time_seconds: int = 0
    time_by_map: list[MapTime] = []
