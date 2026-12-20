import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from .config import settings

connect_args = {}
if settings.database_url.startswith("sqlite"):
    connect_args["check_same_thread"] = False

engine = create_engine(settings.database_url, connect_args=connect_args)

# Enable WAL mode for SQLite — allows concurrent reads during writes
if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def backup_sqlite_database(database_path: str, backup_dir: str, keep: int = 7) -> str | None:
    """Take a consistent snapshot, including transactions still in SQLite's WAL."""
    if not os.path.isfile(database_path):
        return None
    directory = Path(backup_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"runlog_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.db"
    destination = directory / name
    temporary = destination.with_suffix(".tmp")
    try:
        with closing(sqlite3.connect(Path(database_path).resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(temporary)) as target:
                source.backup(target)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted(directory.glob("runlog_*.db"), reverse=True)[keep:]:
        old.unlink()
    return str(destination)
