"""Validated Marathon rules shared by capture, recognition, and diagnostics."""

from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import re
import threading

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_LIFECYCLE_CONTEXTS = {
    "lobby": ["SHELLS", "VAULT", "ARMORY", "FACTIONS"],
    "loadout": ["LOADOUT", "SHELL", "SHELLS", "PRIMARY WEAPON", "SECONDARY WEAPON"],
    "crew": ["CREW", "SOLO", "DUO", "DUOS", "TRIO", "TRIOS"],
    "deployment": ["COLONY", "RESTRICTED", "TCIV", "TCIU"],
    "report": ["COMBATANT ELIMINATIONS", "RUNNER ELIMINATIONS", "CREW REVIVES", "INVENTORY VALUE", "RUN TIME"],
}


class GameProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1, le=1)
    id: str
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=60)
    window_titles: list[str] = Field(min_length=1, max_length=10)
    process_names: list[str] = Field(min_length=1, max_length=10)
    regions: dict[str, tuple[float, float, float, float]]
    stat_labels: dict[str, list[str]]
    required_fields: list[str]
    maps: list[str] = []
    shells: list[str] = []
    shell_release_dates: dict[str, date] = Field(default_factory=dict)
    anchors: dict[str, list[str]] = {}
    lifecycle_contexts: dict[str, list[str]] = Field(default_factory=lambda: deepcopy(DEFAULT_LIFECYCLE_CONTEXTS))

    @model_validator(mode="after")
    def validate_shell_release_dates(self):
        if self.shell_release_dates.keys() - set(self.shells):
            raise ValueError("Shell release dates must use names from the profile roster")
        return self

    @field_validator("lifecycle_contexts")
    @classmethod
    def validate_lifecycle_contexts(cls, value):
        if set(value) - DEFAULT_LIFECYCLE_CONTEXTS.keys():
            raise ValueError("Unknown lifecycle context group")
        merged = deepcopy(DEFAULT_LIFECYCLE_CONTEXTS)
        for group, aliases in value.items():
            normalized = [" ".join(re.findall(r"[a-z0-9]+", alias.casefold())) for alias in aliases]
            if (not 1 <= len(aliases) <= 24 or any(not alias or len(alias) > 100 for alias in aliases)
                    or any(not item for item in normalized) or len(set(normalized)) != len(normalized)):
                raise ValueError("Lifecycle contexts require distinct nonempty aliases of at most 100 characters")
            merged[group] = [alias.strip() for alias in aliases]
        return merged

    @field_validator("id")
    @classmethod
    def validate_id(cls, value):
        if value != "marathon":
            raise ValueError("Only Marathon detection profiles are supported")
        return value

    @field_validator("regions")
    @classmethod
    def validate_regions(cls, value):
        required = {"hud", "lobby", "crew", "deploy", "endgame", "killfeed"}
        if set(value) != required:
            raise ValueError("Profile must define all six capture regions")
        for box in value.values():
            x1, y1, x2, y2 = box
            if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
                raise ValueError("Capture regions must be ordered fractions between zero and one")
        return value

    @field_validator("window_titles", "process_names")
    @classmethod
    def validate_identifiers(cls, value):
        if any(not item.strip() or len(item) > 200 for item in value):
            raise ValueError("Game identifiers must contain nonempty text")
        return value


_BUILTIN_DIR = Path(__file__).parent / "profiles"
_lock = threading.RLock()
_cache = {}


def canonical_shell_name(profile: dict, value: str | None) -> str | None:
    if not value:
        return None
    key = value.strip().casefold()
    return next((name for name in profile.get("shells", []) if name.casefold() == key), None)


def shell_identity_instructions(profile: dict) -> str:
    names = json.dumps(profile.get("shells", []), ensure_ascii=False)
    return (f"Allowed shell names in the Marathon profile: {names}. "
            "Read the local player's selected shell label when visible. "
            "A roster, announcement, or another player's label does not identify the local shell. "
            "Return null if the evidence is ambiguous.")


def _override_path(game_id):
    from .config import _RUNLOG_ROOT
    return Path(_RUNLOG_ROOT) / "profiles" / f"{game_id}.json"


def get_game_profile(game_id="marathon") -> dict:
    """Return an isolated copy, reloading a validated local update when it changes."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", game_id):
        raise ValueError("Invalid game profile ID")
    builtin = _BUILTIN_DIR / f"{game_id}.json"
    if not builtin.is_file():
        raise ValueError("This game does not have an installed processor")
    override = _override_path(game_id)
    path = override if override.is_file() else builtin
    fingerprint = (str(path), path.stat().st_mtime_ns, path.stat().st_size)
    with _lock:
        cached = _cache.get(game_id)
        if cached and cached[0] == fingerprint:
            return deepcopy(cached[1])
        try:
            profile = GameProfile.model_validate_json(path.read_text(encoding="utf-8"))
            if profile.id != game_id:
                raise ValueError("Profile ID does not match its filename")
        except (OSError, ValueError) as error:
            if path == builtin:
                raise
            print(f"[profiles] Invalid local profile, using bundled version: {error}")
            profile = GameProfile.model_validate_json(builtin.read_text(encoding="utf-8"))
        data = profile.model_dump(mode="json")
        _cache[game_id] = (fingerprint, data)
        return deepcopy(data)


def install_game_profile(data: dict) -> dict:
    """Atomically install a data-only update and retain the previous valid profile."""
    profile = GameProfile.model_validate(data)
    path = _override_path(profile.id)
    with _lock:
        current = get_game_profile(profile.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = path.with_suffix(".previous.json")
        previous_temporary = previous.with_suffix(".tmp")
        previous_temporary.write_text(json.dumps(current, indent=2), encoding="utf-8")
        previous_temporary.replace(previous)
        temporary = path.with_suffix(".tmp")
        try:
            temporary.write_text(profile.model_dump_json(indent=2), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        _cache.pop(profile.id, None)
    return get_game_profile(profile.id)


def rollback_game_profile(game_id="marathon") -> dict:
    with _lock:
        get_game_profile(game_id)
        path = _override_path(game_id).with_suffix(".previous.json")
        if not path.is_file():
            raise ValueError("No previous profile is available")
        return install_game_profile(json.loads(path.read_text(encoding="utf-8")))
