"""Startup owns migrations, and user edits retain valid Marathon relationships."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.runs import create_run, update_run
from app.api.spawns import CoordsUpdateById, create_spawn, invalidate_heatmap_cache, spawn_heatmap
from app.api import settings_api
from app.database import Base
from app.models import Run, SpawnPoint
from app.run_evidence import apply_analysis_to_run
from app.schemas import RunCreate, RunUpdate, SpawnPointCreate


class LifecycleValidationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def run_isolated(self, script):
        environment = dict(os.environ)
        environment["APPDATA"] = str(self.root / "appdata")
        environment["DATABASE_URL"] = "sqlite:///" + str(self.root / "runlog.db").replace("\\", "/")
        result = subprocess.run([sys.executable, "-c", dedent(script)], env=environment,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_import_does_not_write_and_lifespan_initializes_versioned_database(self):
        result = self.run_isolated('''
            import importlib, json, os, sqlite3
            from pathlib import Path
            from unittest.mock import patch
            from fastapi.testclient import TestClient
            import app.main as main
            from app.database import engine
            database = Path(engine.url.database)
            assert not database.exists()
            assert not Path(os.environ["APPDATA"]).exists()
            with patch("app.api.capture_api.ensure_engine_started") as start, patch("app.api.capture_api.shutdown_engine") as stop:
                with TestClient(main.app) as client:
                    assert client.get('/').json()['status'] == 'running'
                    main.get_or_create_session()
                assert start.call_count == stop.call_count == 1
            with sqlite3.connect(database) as connection:
                version = connection.execute('PRAGMA user_version').fetchone()[0]
                indexes = {row[1] for row in connection.execute('PRAGMA index_list(runs)')}
            backups = list((Path(os.environ["APPDATA"])/'runlog/marathon/data/backups').glob('*.db'))
            importlib.reload(main)
            assert len(list((Path(os.environ["APPDATA"])/'runlog/marathon/data/backups').glob('*.db'))) == len(backups)
            engine.dispose()
            print(json.dumps({'version':version,'compound_indexes':{'ix_runs_map_date','ix_runs_session_date'} <= indexes}))
        ''')
        self.assertEqual(result, {"version": 1, "compound_indexes": True})

    def test_future_schema_is_rejected_without_rewriting_tables(self):
        result = self.run_isolated('''
            import json, os, sqlite3
            database = os.environ['DATABASE_URL'].replace('sqlite:///','',1)
            with sqlite3.connect(database) as connection:
                connection.execute('CREATE TABLE sentinel(value TEXT)')
                connection.execute("INSERT INTO sentinel VALUES ('original')")
                connection.execute('PRAGMA user_version=999')
            from app.main import initialize_database
            from app.database import engine
            try:
                initialize_database()
                raise AssertionError('Future schema accepted')
            except RuntimeError as error:
                assert 'newer version' in str(error)
            with sqlite3.connect(database) as connection:
                value = connection.execute('SELECT value FROM sentinel').fetchone()[0]
                version = connection.execute('PRAGMA user_version').fetchone()[0]
                tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            engine.dispose()
            print(json.dumps({'value':value,'version':version,'tables':tables}))
        ''')
        self.assertEqual(result, {"value": "original", "version": 999, "tables": ["sentinel"]})

    def test_create_and_update_share_numeric_and_map_validation(self):
        for schema in (RunCreate, RunUpdate):
            self.assertEqual(schema(map_name="  outPOST ", loot_value_total=-1226).map_name, "Outpost")
            with self.assertRaises(ValidationError):
                schema(runner_eliminations=-1)
            with self.assertRaises(ValidationError):
                schema(vault_value=float("inf"))
        for values in ({"x": float("nan")}, {"y": 101}):
            with self.assertRaises(ValidationError):
                SpawnPointCreate(map_name="Outpost", **values)
        with self.assertRaises(ValidationError):
            CoordsUpdateById(id=1, x=-1, y=20)

    def test_map_changes_clear_spawn_link_and_cross_map_links_are_rejected(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db:
            first = SpawnPoint(map_name="Outpost", spawn_location="First")
            second = SpawnPoint(map_name="Perimeter", spawn_location="Second")
            db.add_all([first, second])
            db.flush()
            run = Run(map_name="Outpost", spawn_point_id=first.id)
            db.add(run)
            db.commit()
            with self.assertRaises(HTTPException) as caught:
                update_run(run.id, RunUpdate(spawn_point_id=second.id), db)
            self.assertEqual(caught.exception.status_code, 422)
            update_run(run.id, RunUpdate(map_name="Perimeter"), db)
            self.assertIsNone(run.spawn_point_id)
            self.assertIsNone(run.field_overrides["spawn_point_id"])
            with self.assertRaises(HTTPException):
                create_spawn(SpawnPointCreate(run_id=run.id, map_name="Outpost"), db)
        engine.dispose()

    def test_uploaded_spawn_links_run_history_and_heatmap_in_the_same_commit(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.addCleanup(invalidate_heatmap_cache)
        with sessionmaker(bind=engine)() as db:
            run = create_run(RunCreate(loot_value_total=-25), db)
            free = create_spawn(SpawnPointCreate(map_name="Outpost", spawn_location="Free"), db)
            self.assertIsNone(free.run_id)
            self.assertEqual(spawn_heatmap(db=db)[0]["total_spawns"], 0)
            linked = create_spawn(SpawnPointCreate(run_id=run.id, map_name="Outpost", spawn_location="My pin"), db)
            db.expire_all()
            self.assertEqual((run.spawn_point_id, run.spawn_location, run.map_name), (linked.id, "My pin", "Outpost"))
            self.assertEqual(run.field_overrides["spawn_point_id"], linked.id)
            entries = spawn_heatmap(db=db)[0]
            self.assertEqual(entries["total_spawns"], 1)
            pin = next(item for item in entries["locations"] if item["location"] == "My pin")
            self.assertEqual((pin["count"], pin["survival_rate"], pin["avg_loot"]), (1, None, -25))
            with self.assertRaises(HTTPException):
                create_spawn(SpawnPointCreate(run_id=run.id, map_name="Perimeter"), db)
            self.assertEqual(db.query(SpawnPoint).count(), 2)
            self.assertEqual(run.spawn_point_id, linked.id)

    def test_startup_preserves_renamed_seed_and_repairs_only_unambiguous_spawn_links(self):
        result = self.run_isolated('''
            import json
            from app.api.spawns import SpawnRename, rename_spawn
            from app.database import SessionLocal
            from app.main import initialize_database
            from app.models import Run, SpawnPoint
            initialize_database()
            with SessionLocal() as db:
                seed = db.query(SpawnPoint).filter_by(map_name="Dire Marsh", spawn_location="AI Uplink").one()
                seed.x, seed.y = 5, 12
                linked = Run(map_name=seed.map_name, spawn_point_id=seed.id)
                recoverable = Run()
                cleared = Run(map_name="Perimeter", field_overrides={"spawn_point_id": None})
                other_map = Run(map_name="Outpost")
                ambiguous = Run(map_name="Perimeter")
                db.add_all([linked, recoverable, cleared, other_map, ambiguous])
                db.flush()
                for run in (recoverable, cleared, other_map, ambiguous, ambiguous):
                    db.add(SpawnPoint(map_name="Perimeter", spawn_location="Upload", run_id=run.id))
                db.commit()
                seed_id = seed.id
                ids = [r.id for r in (linked, recoverable, cleared, other_map, ambiguous)]
                rename_spawn(SpawnRename(id=seed_id, spawn_location="My Uplink"), db)
                count = db.query(SpawnPoint).count()
            for _ in range(2):
                initialize_database()
            with SessionLocal() as db:
                linked, recoverable, cleared, other_map, ambiguous = [db.get(Run, i) for i in ids]
                print(json.dumps({"stable": db.query(SpawnPoint).count() == count,
                    "old_name": db.query(SpawnPoint).filter_by(map_name="Dire Marsh", spawn_location="AI Uplink").count(),
                    "linked": [linked.spawn_point_id == seed_id, linked.spawn_location, linked.spawn_point.x, linked.spawn_point.y],
                    "recovered": [recoverable.spawn_location, recoverable.map_name],
                    "untouched": [r.spawn_point_id for r in (cleared, other_map, ambiguous)]}))
        ''')
        self.assertEqual(result, {"stable": True, "old_name": 0, "linked": [True, "My Uplink", 5, 12],
                                  "recovered": ["Upload", "Perimeter"], "untouched": [None, None, None]})

    def test_optional_api_model_overrides_reject_invalid_identifiers(self):
        with patch.object(settings_api, "_load_settings", return_value={}), \
                patch.object(settings_api, "_save_settings") as save:
            settings_api.update_config(settings_api.ConfigUpdate(key="capture_model_id", value="claude-example-20261115"))
            self.assertEqual(save.call_args.args[0]["capture_model_id"], "claude-example-20261115")
            for value in (True, "../model", "model\nInjected"):
                with self.assertRaises(HTTPException):
                    settings_api.update_config(settings_api.ConfigUpdate(key="capture_model_id", value=value))

    def test_variant_tracks_the_corrected_map_through_reprocessing(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db:
            run = create_run(RunCreate(map_name="Dire Marsh", map_variant="Day"), db)
            update_run(run.id, RunUpdate(map_variant="Night"), db)
            update_run(run.id, RunUpdate(map_name="Outpost"), db)
            self.assertIsNone(run.map_variant)
            self.assertNotIn("map_variant", run.field_evidence)
            self.assertNotIn("map_variant", run.field_overrides)
            apply_analysis_to_run(run, {"map_name": "Dire Marsh", "map_variant": "Night",
                                        "field_evidence": {"map_variant": {"value": "Night"}}})
            self.assertEqual(run.map_name, "Outpost")
            self.assertIsNone(run.map_variant)
            self.assertNotIn("map_variant", run.field_evidence)
            for apply in (lambda: update_run(run.id, RunUpdate(map_variant="Day"), db),
                          lambda: create_run(RunCreate(map_variant="Night"), db)):
                with self.assertRaises(HTTPException) as caught:
                    apply()
                self.assertEqual(caught.exception.status_code, 422)
            update_run(run.id, RunUpdate(map_name="Dire Marsh"), db)
            apply_analysis_to_run(run, {"map_name": "Dire Marsh", "map_variant": "Day"})
            self.assertEqual(run.map_variant, "Day")
            apply_analysis_to_run(run, {"map_name": "Outpost", "map_variant": "Night",
                                        "field_evidence": {"map_variant": {"value": "Night"}}})
            self.assertEqual(run.map_variant, "Day")
            self.assertNotIn("map_variant", run.field_evidence)
            update_run(run.id, RunUpdate(map_variant=None), db)
            apply_analysis_to_run(run, {"map_variant": "Night"})
            self.assertIsNone(run.map_variant)
            self.assertIsNone(run.field_overrides["map_variant"])
        engine.dispose()

    def test_outcome_derives_deaths_until_deaths_are_explicitly_corrected(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db:
            run = create_run(RunCreate(), db)
            for outcome, deaths in ((False, 1), (True, 0), (None, None)):
                update_run(run.id, RunUpdate(survived=outcome), db)
                apply_analysis_to_run(run, {"survived": False, "deaths": 7,
                                            "field_evidence": {"deaths": {"value": 7}}})
                self.assertEqual(run.deaths, deaths)
                self.assertNotIn("deaths", run.field_overrides)
                self.assertEqual(run.field_evidence["deaths"]["value"], deaths)
                self.assertEqual(run.field_evidence["deaths"]["method"], "terminal_outcome")
            for value in (2, 0, None):
                update_run(run.id, RunUpdate(deaths=value), db)
                update_run(run.id, RunUpdate(survived=True), db)
                apply_analysis_to_run(run, {"survived": False, "deaths": 1})
                self.assertEqual(run.deaths, value)
                self.assertEqual(run.field_overrides["deaths"], value)
                self.assertEqual(run.field_evidence["deaths"]["value"], value)
                self.assertEqual(run.field_evidence["deaths"]["method"], "human")
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
