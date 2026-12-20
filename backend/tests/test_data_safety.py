"""Regression checks use disposable SQLite databases and synthetic images only."""

import asyncio
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base, backup_sqlite_database
from app.models import Run, SpawnPoint
from app.schemas import RunCreate, RunUpdate, RunOut, ParsedScreenshot
from app.run_evidence import apply_analysis_to_run, apply_run_corrections
from app.api.runs import run_evidence_image, update_run
from app.api.stats import get_overview_stats, stats_by_map
from app.api.spawns import invalidate_heatmap_cache, spawn_heatmap
from app.api import settings_api, sse


class DataSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.directory.cleanup()

    def test_null_is_saved_and_serialized_and_explicit_corrections_survive(self):
        run = Run(kills=None, combatant_eliminations=None, survived=True, deaths=0)
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        self.assertIsNone(RunOut.model_validate(run).kills)
        update_run(run.id, RunUpdate(survived=None, combatant_eliminations=0), self.db)
        self.assertIsNone(run.deaths)
        self.assertEqual(run.combatant_eliminations, 0)
        apply_analysis_to_run(run, {"survived": True, "deaths": 0, "combatant_eliminations": 7})
        self.assertIsNone(run.survived)
        self.assertIsNone(run.deaths)
        self.assertEqual(run.combatant_eliminations, 0)
        self.assertEqual(run.field_evidence["combatant_eliminations"]["method"], "human")

    def test_component_correction_recomputes_kills_and_invalidates_report(self):
        run = Run(combatant_eliminations=2, runner_eliminations=1, kills=3, grade="A", summary="old")
        apply_run_corrections(run, {"runner_eliminations": 0})
        self.assertEqual(run.kills, 2)
        self.assertIsNone(run.grade)
        self.assertIsNone(run.summary)
        self.assertNotIn("summary", run.field_overrides)
        apply_analysis_to_run(run, {"combatant_eliminations": 4, "runner_eliminations": 9, "kills": 13})
        self.assertEqual((run.combatant_eliminations, run.runner_eliminations, run.kills), (4, 0, 4))

    def test_correction_schema_rejects_unrecognized_or_negative_values(self):
        with self.assertRaises(ValidationError):
            RunUpdate(recording_path="C:/other/file.mp4")
        with self.assertRaises(ValidationError):
            RunUpdate(runner_eliminations=-1)

    def test_signed_inventory_value_round_trips_without_allowing_nonfinite_values(self):
        for schema in (RunCreate, RunUpdate, ParsedScreenshot):
            with self.subTest(schema=schema.__name__):
                self.assertEqual(schema(loot_value_total=-1226).loot_value_total, -1226)
                for value in (float("inf"), float("-inf"), float("nan")):
                    with self.assertRaises(ValidationError):
                        schema(loot_value_total=value)
        run = Run(loot_value_total=-1226)
        self.db.add(run)
        self.db.commit()
        self.assertEqual(RunOut.model_validate(run).loot_value_total, -1226)
        update_run(run.id, RunUpdate(loot_value_total=-850), self.db)
        self.assertEqual(RunOut.model_validate(run).loot_value_total, -850)
        self.assertEqual(run.field_overrides["loot_value_total"], -850)
        run.loot_value_total = float("inf")
        with self.assertRaises(ValidationError):
            RunOut.model_validate(run)
        with self.assertRaises(ValidationError):
            RunCreate(combatant_eliminations=-1)

    def test_reprocessing_cannot_restore_report_based_on_rejected_ocr_values(self):
        run = Run(combatant_eliminations=7, runner_eliminations=0, kills=7, grade="B", summary="Zero runner kills")
        apply_run_corrections(run, {"runner_eliminations": 6})
        apply_analysis_to_run(run, {
            "combatant_eliminations": 7, "runner_eliminations": 0, "kills": 7,
            "grade": "B", "summary": "Zero runner kills",
            "field_evidence": {"grade": {"value": "B", "method": "rule"}},
        })
        self.assertEqual((run.runner_eliminations, run.kills), (6, 13))
        self.assertIsNone(run.grade)
        self.assertIsNone(run.summary)
        self.assertNotIn("grade", run.field_evidence)

    def test_reprocessing_preserves_explicit_human_report_overrides(self):
        run = Run(combatant_eliminations=7, runner_eliminations=0)
        apply_run_corrections(run, {"runner_eliminations": 6, "grade": "S", "summary": "My review"})
        apply_analysis_to_run(run, {"runner_eliminations": 0, "grade": "B", "summary": "Rejected automated report"})
        self.assertEqual((run.grade, run.summary), ("S", "My review"))

    def test_career_kd_counts_only_paired_observations_and_preserves_totals(self):
        self.db.add_all([Run(runner_eliminations=3), Run(deaths=4)])
        self.db.commit()
        overview = get_overview_stats(self.db)
        self.assertEqual((overview.known_kd_samples, overview.kd_ratio), (0, 0.0))
        self.assertEqual((overview.total_pvp_kills, overview.total_deaths), (3, 4))
        self.db.add(Run(runner_eliminations=0, deaths=0))
        self.db.commit()
        overview = get_overview_stats(self.db)
        self.assertEqual((overview.known_kd_samples, overview.kd_ratio), (1, 0.0))
        self.db.add(Run(runner_eliminations=6, deaths=2))
        self.db.commit()
        overview = get_overview_stats(self.db)
        self.assertEqual((overview.known_kd_samples, overview.kd_ratio), (2, 3.0))
        self.assertEqual((overview.total_pvp_kills, overview.total_deaths), (9, 6))

    def test_aggregates_cover_all_runs_and_exclude_unknown_outcomes(self):
        self.db.add_all([
            Run(map_name="Outpost", survived=True, kills=5, combatant_eliminations=4,
                runner_eliminations=1, deaths=0, loot_value_total=1200, duration_seconds=90),
            Run(map_name="Outpost", survived=None, kills=None, combatant_eliminations=None,
                runner_eliminations=None, deaths=None, loot_value_total=None, duration_seconds=None),
            Run(map_name="Outpost", survived=False, kills=2, combatant_eliminations=2,
                runner_eliminations=0, deaths=1, loot_value_total=100, duration_seconds=30),
        ])
        self.db.commit()
        overview = get_overview_stats(self.db)
        self.assertEqual(overview.total_pve_kills, 6)
        self.assertEqual(overview.total_pvp_kills, 1)
        self.assertEqual(overview.survival_rate, 50)
        self.assertEqual(overview.avg_loot_per_run, 650)
        self.assertEqual((overview.best_loot, overview.worst_loot), (1200, 100))
        grouped = stats_by_map(None, self.db)[0]
        self.assertEqual((grouped["longest_run"], grouped["shortest_run"]), (90, 30))

    def test_evidence_image_is_bounded_and_confined_to_storage(self):
        source = self.root / "stats.png"
        Image.new("RGB", (100, 80), "white").save(source)
        run = Run(field_evidence={"kills": {"image_path": str(source), "bbox": [10, 20, 30, 50]}})
        self.db.add(run)
        self.db.commit()
        with patch("app.config._DATA_DIR", str(self.root)), patch.object(settings_api, "get_config_value", return_value=""):
            response = run_evidence_image(run.id, "kills", self.db)
            with Image.open(io.BytesIO(response.body)) as image:
                self.assertEqual(image.size, (20, 30))
            run.field_evidence = {"kills": {"image_path": "C:/outside/user-private.png"}}
            with self.assertRaises(HTTPException) as error:
                run_evidence_image(run.id, "kills", self.db)
            self.assertEqual(error.exception.status_code, 403)

            run.field_evidence = {"kills": {"observations": [
                {"image_path": str(source), "bbox": [5, 10, 16, 25]},
                {"image_path": "C:/outside/user-private.png"},
            ]}}
            response = run_evidence_image(run.id, "kills", self.db, observation=0)
            with Image.open(io.BytesIO(response.body)) as image:
                self.assertEqual(image.size, (11, 15))
            for index, expected in ((1, 403), (2, 404)):
                with self.subTest(index=index), self.assertRaises(HTTPException) as error:
                    run_evidence_image(run.id, "kills", self.db, observation=index)
                self.assertEqual(error.exception.status_code, expected)

    def test_settings_merge_independent_stale_snapshots(self):
        with patch.object(settings_api, "_SETTINGS_FILE", str(self.root / "settings.json")):
            settings_api._save_settings({"model": "sonnet", "fps": 30})
            first, second = settings_api._load_settings(), settings_api._load_settings()
            first["model"] = "haiku"
            second["fps"] = 60
            settings_api._save_settings(first)
            settings_api._save_settings(second)
            self.assertEqual(settings_api._load_settings(), {"model": "haiku", "fps": 60})

    def test_backup_includes_uncheckpointed_wal(self):
        source = self.root / "source.db"
        writer = sqlite3.connect(source)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE evidence (value INTEGER)")
            writer.execute("INSERT INTO evidence VALUES (42)")
            writer.commit()
            backup = backup_sqlite_database(str(source), str(self.root / "backups"))
            reader = sqlite3.connect(backup)
            try:
                self.assertEqual(reader.execute("SELECT value FROM evidence").fetchone()[0], 42)
            finally:
                reader.close()
        finally:
            writer.close()

    def test_storage_conflict_keeps_destination_and_source(self):
        old, new = self.root / "old", self.root / "new"
        old.mkdir()
        new.mkdir()
        (old / "run.mp4").write_bytes(b"source")
        (new / "run.mp4").write_bytes(b"different")
        with self.assertRaises(Exception):
            settings_api._copy_storage_tree(old, new)
        self.assertEqual((old / "run.mp4").read_bytes(), b"source")
        self.assertEqual((new / "run.mp4").read_bytes(), b"different")

    def _storage_fixture(self):
        source = self.root / "source"
        run_dir = source / "clips" / "run_test"
        run_dir.mkdir(parents=True)
        media = run_dir / "run_test.mp4"
        media.write_bytes(b"synthetic recording")
        run = Run(recording_path=str(media), capture_source=str(media),
                  field_evidence={"kills": {"image_path": str(run_dir / "stats.png")}})
        (run_dir / "stats.png").write_bytes(b"synthetic image")
        self.db.add(run)
        self.db.commit()
        return source, media, run.id

    def test_storage_migration_publishes_only_copied_paths_and_preserves_source(self):
        source, media, identifier = self._storage_fixture()
        target = self.root / "destination"
        from app.api import capture_api
        with patch.object(settings_api, "_DATA_DIR", str(source)), patch.object(settings_api, "_STORAGE_DIR", str(source)), \
             patch.object(settings_api, "_SETTINGS_FILE", str(self.root / "settings.json")), \
             patch("app.database.SessionLocal", sessionmaker(bind=self.engine)), patch.object(capture_api, "_engine", None):
            result = settings_api.migrate_storage(settings_api.MigrateStorageRequest(new_path=str(target)))
            self.db.expire_all()
            run = self.db.get(Run, identifier)
            self.assertEqual(result["status"], "migrated")
            self.assertEqual(run.recording_path, str(target / "clips" / "run_test" / media.name))
            self.assertEqual(run.capture_source, run.recording_path)
            self.assertTrue(Path(run.field_evidence["kills"]["image_path"]).exists())
            self.assertTrue(media.exists())
            self.assertEqual(settings_api._load_settings()["storage_path"], str(target))

    def test_storage_commit_failure_restores_paths_and_settings(self):
        source, media, identifier = self._storage_fixture()
        target = self.root / "destination"
        from app.api import capture_api
        failing_session = sessionmaker(bind=self.engine)()
        with patch.object(settings_api, "_DATA_DIR", str(source)), patch.object(settings_api, "_STORAGE_DIR", str(source)), \
             patch.object(settings_api, "_SETTINGS_FILE", str(self.root / "settings.json")), \
             patch("app.database.SessionLocal", return_value=failing_session), patch.object(capture_api, "_engine", None), \
             patch.object(failing_session, "commit", side_effect=RuntimeError("simulated commit failure")):
            settings_api._save_settings({"storage_path": str(source)})
            with self.assertRaises(HTTPException):
                settings_api.migrate_storage(settings_api.MigrateStorageRequest(new_path=str(target)))
            self.db.expire_all()
            self.assertEqual(self.db.get(Run, identifier).recording_path, str(media))
            self.assertEqual(settings_api._load_settings()["storage_path"], str(source))
            self.assertTrue(media.exists())

    def test_legacy_startup_is_repeatable_and_preserves_user_spawns(self):
        script = dedent('''
            import json
            from concurrent.futures import ThreadPoolExecutor
            from sqlalchemy import inspect
            from sqlalchemy.schema import CreateTable
            from app.database import Base, engine, SessionLocal
            from app.models import Run, SpawnPoint, Session
            added = {"game_id", "profile_version", "capture_mode", "capture_source", "field_evidence", "field_overrides", "needs_review"}
            Base.metadata.create_all(engine, tables=[table for name, table in Base.metadata.tables.items() if name != "runs"])
            ddl = str(CreateTable(Run.__table__).compile(engine))
            ddl = "\\n".join(line for line in ddl.splitlines() if not any(line.strip().startswith(name + " ") for name in added))
            with engine.begin() as connection:
                connection.exec_driver_sql(ddl)
                connection.exec_driver_sql("INSERT INTO runs (id, map_name, kills) VALUES (1, 'Outpost', 0)")
                connection.exec_driver_sql("INSERT INTO spawn_points (map_name, spawn_location, x, y) VALUES ('Outpost', 'My marker', 20, 30)")
            import app.main as main
            main.initialize_database()
            with ThreadPoolExecutor(max_workers=6) as pool:
                identifiers = list(pool.map(lambda _: main.get_or_create_session(), range(20)))
            with SessionLocal() as db:
                run = db.get(Run, 1)
                result = {"game": run.game_id, "mode": run.capture_mode, "kills": run.kills,
                          "custom_spawns": db.query(SpawnPoint).filter_by(spawn_location="My marker").count(),
                          "sessions": db.query(Session).count(), "session_ids": len(set(identifiers))}
            import importlib
            importlib.reload(main)
            main.initialize_database()
            result["columns"] = sorted(added.intersection({column["name"] for column in inspect(engine).get_columns("runs")}))
            print(json.dumps(result))
        ''')
        environment = dict(os.environ)
        environment["APPDATA"] = str(self.root / "appdata")
        environment["DATABASE_URL"] = "sqlite:///" + str(self.root / "legacy.db").replace("\\", "/")
        process = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout.strip().splitlines()[-1])
        self.assertEqual((result["game"], result["mode"], result["kills"]), ("marathon", "video", 0))
        self.assertEqual((result["custom_spawns"], result["sessions"], result["session_ids"]), (1, 1, 1))
        self.assertEqual(len(result["columns"]), 7)


class EventThreadSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_broadcast_wakes_listener_without_keepalive_delay(self):
        queue = asyncio.Queue(maxsize=2)
        listener = (asyncio.get_running_loop(), queue)
        with sse._listeners_lock:
            sse._listeners.append(listener)
        try:
            worker = threading.Thread(target=sse.broadcast, args=("capture_status", {"recording": True}))
            worker.start()
            event = await asyncio.wait_for(queue.get(), timeout=1)
            worker.join()
            self.assertTrue(event["data"]["recording"])
        finally:
            with sse._listeners_lock:
                sse._listeners.remove(listener)


if __name__ == "__main__":
    unittest.main()
