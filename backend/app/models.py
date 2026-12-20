from datetime import datetime, timezone


def _utcnow():
    return datetime.now(timezone.utc)
from sqlalchemy import (
    Column, Integer, String, Boolean, Float, Text, DateTime, ForeignKey, JSON,
    func, insert, literal, select,
)
from sqlalchemy.orm import relationship

from .database import Base


class Runner(Base):
    __tablename__ = "runners"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    icon = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    loadouts = relationship("Loadout", back_populates="runner")
    runs = relationship("Run", back_populates="runner")

    @classmethod
    def for_shell(cls, db, name: str, *, create: bool = True):
        match = func.lower(cls.name) == name.casefold()
        if create:
            # SQLite checks and inserts in one write statement even across sessions.
            already_exists = select(cls.id).where(match).exists()
            db.execute(insert(cls.__table__).from_select(
                ["name"], select(literal(name)).where(~already_exists)))
        return db.scalar(select(cls).where(match).order_by(cls.id).limit(1))


class Weapon(Base):
    __tablename__ = "weapons"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    weapon_type = Column(String(50), nullable=True)  # primary, secondary
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)


class Loadout(Base):
    __tablename__ = "loadouts"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    runner_id = Column(Integer, ForeignKey("runners.id"), nullable=True)
    primary_weapon = Column(String(100), nullable=True)
    secondary_weapon = Column(String(100), nullable=True)
    mods = Column(JSON, nullable=True)
    gear = Column(JSON, nullable=True)
    notes = Column(Text, nullable=True)
    screenshot_path = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    runner = relationship("Runner", back_populates="loadouts")
    runs = relationship("Run", back_populates="loadout")


class Run(Base):
    __tablename__ = "runs"

    id = Column(Integer, primary_key=True, index=True)
    runner_id = Column(Integer, ForeignKey("runners.id"), nullable=True, index=True)
    loadout_id = Column(Integer, ForeignKey("loadouts.id"), nullable=True)
    map_name = Column(String(100), nullable=True, index=True)
    map_variant = Column(String(20), nullable=True, index=True)  # Dire Marsh: Day | Night
    date = Column(DateTime, default=_utcnow, index=True)
    survived = Column(Boolean, nullable=True, index=True)
    kills = Column(Integer, nullable=True)
    combatant_eliminations = Column(Integer, nullable=True)
    runner_eliminations = Column(Integer, nullable=True)
    deaths = Column(Integer, nullable=True)
    assists = Column(Integer, nullable=True)
    crew_revives = Column(Integer, nullable=True)
    loot_extracted = Column(JSON, nullable=True)
    loot_value_total = Column(Float, nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    squad_size = Column(Integer, nullable=True)
    squad_members = Column(JSON, nullable=True)
    screenshot_path = Column(String(500), nullable=True)
    primary_weapon = Column(String(100), nullable=True)
    secondary_weapon = Column(String(100), nullable=True)
    killed_by = Column(String(100), nullable=True)
    killed_by_damage = Column(Integer, nullable=True)
    killed_by_weapon = Column(String(100), nullable=True)
    damage_contributors = Column(JSON, nullable=True)  # [{name, damage, finished}]
    starting_loadout_value = Column(Float, nullable=True)  # Inventory value before deploying
    player_level = Column(Integer, nullable=True)  # Runner level from HUD (top-left)
    vault_value = Column(Float, nullable=True)  # Total vault value from HUD (gear icon, top-left)
    player_gamertag = Column(String(100), nullable=True)  # Local player's gamertag (center of squad UI)
    notes = Column(Text, nullable=True)
    grade = Column(String(2), nullable=True, index=True)  # S, A, B, C, D, F
    summary = Column(Text, nullable=True)  # Sonnet's narrative story of the run
    recording_path = Column(String(500), nullable=True)  # Path to kept full recording
    viewed = Column(Boolean, default=False, index=True)  # Whether user has seen this run
    is_favorite = Column(Boolean, default=False, index=True)  # User-favorited run
    is_ranked = Column(Boolean, default=False, index=True)  # Ranked mode run
    session_id = Column(Integer, ForeignKey("sessions.id"), nullable=True, index=True)
    spawn_point_id = Column(Integer, ForeignKey("spawn_points.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=_utcnow)

    game_id = Column(String(100), nullable=False, default="marathon", server_default="marathon", index=True)
    profile_version = Column(String(100), nullable=True)
    capture_mode = Column(String(20), nullable=False, default="video", server_default="video")
    capture_source = Column(String(1000), nullable=True, unique=True, index=True)
    field_evidence = Column(JSON, nullable=True)
    field_overrides = Column(JSON, nullable=True)
    needs_review = Column(Boolean, nullable=False, default=False, server_default="0", index=True)

    runner = relationship("Runner", back_populates="runs")
    loadout = relationship("Loadout", back_populates="runs")
    session = relationship("Session", back_populates="runs")
    spawn_point = relationship("SpawnPoint", back_populates="runs", foreign_keys=[spawn_point_id])

    @property
    def spawn_location(self) -> str | None:
        if self.spawn_point:
            return self.spawn_point.spawn_location
        return None

    @property
    def shell_name(self) -> str | None:
        return self.runner.name if self.runner else None


class SpawnPoint(Base):
    __tablename__ = "spawn_points"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, ForeignKey("runs.id"), nullable=True)
    map_name = Column(String(100), nullable=False)
    spawn_location = Column(String(200), nullable=True)
    x = Column(Float, nullable=True)  # % position on map image (0-100)
    y = Column(Float, nullable=True)  # % position on map image (0-100)
    game_coord_x = Column(Float, nullable=True)  # Game coordinate from loading screen (e.g. 10.564070)
    game_coord_y = Column(Float, nullable=True)  # Game coordinate from loading screen (e.g. 195.869476)
    screenshot_path = Column(String(500), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    runs = relationship("Run", back_populates="spawn_point", foreign_keys="Run.spawn_point_id")


class Session(Base):
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, index=True)
    started_at = Column(DateTime, default=_utcnow)
    ended_at = Column(DateTime, nullable=True)
    notes = Column(Text, nullable=True)

    runs = relationship("Run", back_populates="session")
