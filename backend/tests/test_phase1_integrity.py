"""Phase 1 boundaries and reprocessing use synthetic evidence and disposable databases."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import video_processor
from app.alpha.contracts import ExtractionResponse
from app.alpha.processor import AlphaProcessor
from app.database import Base
from app.models import Run, Runner, Session, SpawnPoint
from app.run_evidence import apply_analysis_to_run, apply_run_corrections
from app.api.runs import update_run
from app.schemas import RunUpdate


class Phase1IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name).resolve()
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions() as db:
            session = Session()
            db.add(session)
            db.commit()
            self.session_id = session.id
        self.database_patch = patch("app.database.SessionLocal", self.sessions)
        self.database_patch.start()

    def tearDown(self):
        self.database_patch.stop()
        self.engine.dispose()
        self.directory.cleanup()

    def analysis(self, **values):
        return {"map_name": "Outpost", "shell_name": "Triage", "spawn_coordinates": [20.0, 30.0],
                "_session_id": self.session_id, **values}

    def test_reprocessing_updates_shell_and_map_spawn_in_place(self):
        source = str(self.root / "capture.json")
        identifier = video_processor.save_run_to_db(self.analysis(), capture_source=source)
        self.assertIsNotNone(identifier)
        repeated = video_processor.save_run_to_db(self.analysis(map_name="Perimeter", shell_name="Vandal"),
                                                  capture_source=source, existing_run_id=identifier)
        with self.sessions() as db:
            run = db.get(Run, identifier)
            self.assertEqual(repeated, identifier)
            self.assertEqual(db.query(Run).count(), 1)
            self.assertEqual((run.runner.name, run.spawn_point.map_name), ("Vandal", "Perimeter"))

    def test_corrected_map_and_runner_remain_authoritative(self):
        source = str(self.root / "capture.json")
        identifier = video_processor.save_run_to_db(self.analysis(), capture_source=source)
        with self.sessions() as db:
            run = db.get(Run, identifier)
            runner_id = run.runner_id
            apply_run_corrections(run, {"map_name": "Perimeter", "spawn_point_id": None, "runner_id": runner_id})
            db.commit()
        video_processor.save_run_to_db(self.analysis(shell_name="Vandal"), capture_source=source, existing_run_id=identifier)
        with self.sessions() as db:
            run = db.get(Run, identifier)
            self.assertEqual((run.map_name, run.spawn_point_id, run.runner_id), ("Perimeter", None, runner_id))
            self.assertEqual(db.query(Runner).count(), 1)
            self.assertEqual(db.query(SpawnPoint).count(), 1)

    def test_shell_correction_reuses_runner_and_retains_human_evidence_including_null(self):
        identifier = video_processor.save_run_to_db(self.analysis())
        with self.sessions() as db:
            for label in ("bishop", "BISHOP"):
                run = update_run(identifier, RunUpdate(shell_name=label), db)
                self.assertEqual(run.shell_name, "Bishop")
                self.assertEqual(run.field_evidence["shell_name"]["method"], "human")
            self.assertEqual(db.query(Runner).count(), 2)
            with self.assertRaises(HTTPException):
                update_run(identifier, RunUpdate(shell_name="unlisted"), db)
            with self.assertRaises(HTTPException):
                update_run(identifier, RunUpdate(shell_name="Triage", runner_id=run.runner_id), db)
        for label in ("Bishop", None):
            with self.sessions() as db:
                update_run(identifier, RunUpdate(shell_name=label), db)
            analysis = self.analysis(shell_name="Vandal", field_evidence={
                "shell_name": {"status": "observed", "value": "Vandal"}})
            video_processor.save_run_to_db(analysis, existing_run_id=identifier)
            with self.sessions() as db:
                run = db.get(Run, identifier)
                self.assertEqual(run.shell_name, label)
                self.assertEqual(run.field_evidence["shell_name"]["value"], label)
                self.assertEqual(run.field_evidence["shell_name"]["method"], "human")
                self.assertEqual(db.query(Runner).count(), 2)

    def test_missing_explicit_run_is_not_recreated_and_source_identity_is_preserved(self):
        source = str(self.root / "capture.json")
        identifier = video_processor.save_run_to_db(self.analysis(), capture_source=source)
        video_processor.save_run_to_db(self.analysis(), capture_source=str(self.root / "alias.json"), existing_run_id=identifier)
        with self.sessions() as db:
            self.assertEqual(db.get(Run, identifier).capture_source, source)
            db.delete(db.get(Run, identifier))
            db.commit()
        self.assertIsNone(video_processor.save_run_to_db(self.analysis(), capture_source=source, existing_run_id=identifier))
        with self.sessions() as db:
            self.assertEqual(db.query(Run).count(), 0)

    def test_failed_run_commit_leaves_no_orphan_runner_or_spawn(self):
        failing = self.sessions()
        with patch("app.database.SessionLocal", return_value=failing), \
             patch.object(failing, "commit", side_effect=RuntimeError("simulated database failure")):
            self.assertIsNone(video_processor.save_run_to_db(self.analysis(), capture_source=str(self.root / "capture.json")))
        with self.sessions() as db:
            self.assertEqual((db.query(Run).count(), db.query(Runner).count(), db.query(SpawnPoint).count()), (0, 0, 0))

    def test_shell_names_are_matched_exactly_even_if_profile_contains_sql_wildcards(self):
        from app.game_profiles import get_game_profile
        profile = get_game_profile()
        profile["shells"].append("Triage%")
        with self.sessions() as db:
            db.add(Runner(name="TriageXX"))
            db.commit()
        with patch("app.game_profiles.get_game_profile", return_value=profile):
            identifier = video_processor.save_run_to_db(self.analysis(shell_name="Triage%"))
        with self.sessions() as db:
            self.assertEqual(db.get(Run, identifier).runner.name, "Triage%")
            self.assertEqual(db.query(Runner).count(), 2)

    def test_external_results_reject_invalid_nested_values_and_metadata(self):
        for values in ({"survived": "false"}, {"kills": 1.5}, {"spawn_coordinates": [float("nan"), 4]},
                       {"damage_contributors": [{"name": "runner", "damage": "90"}]},
                       {"loot_extracted": [{"name": "item", "value": float("inf")}]},
                       {"_session_id": self.session_id}, {"recording_path": "private.mp4"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                video_processor._validate_phase1(values)
        parsed = video_processor._validate_phase1({"map_name": "outPOST", "shell_name": "not a shell"})
        self.assertEqual(parsed, {"map_name": "Outpost", "shell_name": None})

    def test_api_only_cloud_phase1_calls_api_schema_without_cli(self):
        folder = self.root / "clips" / "run_20261115_120000"
        screenshots = folder / "screenshots"
        screenshots.mkdir(parents=True)
        video = folder / (folder.name + ".mp4")
        video.write_bytes(b"synthetic video")
        (screenshots / "stats_1.jpg").write_bytes(b"synthetic image")
        with patch("app.api.settings_api.get_config_value", return_value="claude"), \
             patch.object(video_processor.ai_client, "prefer_api", return_value=True), \
             patch.object(video_processor.ai_client, "prefer_cli", return_value=False), \
             patch.object(video_processor.ai_client, "run_api_prompt", return_value=json.dumps({
                 "survived": True, "combatant_eliminations": 2, "runner_eliminations": 0})) as api, \
             patch.object(video_processor.ai_client, "run_cli_prompt") as cli, \
             patch.object(video_processor, "_get_video_duration", return_value=60), \
             patch.object(video_processor.subprocess, "run", return_value=SimpleNamespace(stdout="1920,1080")), \
             patch.object(video_processor, "_analyze_with_screenshots") as legacy, \
             patch.object(video_processor, "save_run_to_db", return_value=123), \
             patch.object(video_processor, "_save_metrics"):
            result = video_processor.process_recording(str(video), str(folder.parent))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["analysis"]["_routing"], "cloud")
        self.assertIs(api.call_args.kwargs["response_schema"], ExtractionResponse)
        cli.assert_not_called()
        legacy.assert_not_called()

    def test_frame_pipeline_honors_cli_preference_with_an_api_key_available(self):
        with patch.object(video_processor, "_get_frame_paths", return_value=["frame.jpg"]), \
             patch.object(video_processor.ai_client, "prefer_api", return_value=False), \
             patch.object(video_processor.ai_client, "find_cli", return_value="claude"), \
             patch.object(video_processor, "_analyze_frames_with_api") as api, \
             patch.object(video_processor, "_analyze_frames_with_cli", return_value={"survived": None}) as cli:
            result = video_processor.analyze_frames_phase1("frames")
        self.assertEqual(result, {"survived": None})
        api.assert_not_called()
        cli.assert_called_once()

    def test_stats_fallback_retains_warning_and_only_owned_valid_partial(self):
        manifest = self.root / "run.stats.json"
        partial = self.root / "run.mp4"
        partial.write_bytes(b"retained original video")
        metadata = {"capture_warning": "Video interrupted", "partial_recording": partial.name}
        with patch("app.config._DATA_DIR", str(self.root)), patch("app.config._STORAGE_DIR", str(self.root)), \
             patch("app.api.settings_api.get_config_value", return_value=""), \
             patch.object(video_processor, "_get_video_duration", return_value=12), \
             patch.object(video_processor, "_get_video_resolution", return_value=1920):
            analysis = self.analysis(survived=True, combatant_eliminations=2, runner_eliminations=0,
                                     deaths=0, crew_revives=0, loot_value_total=100, duration_seconds=12)
            video_processor._capture_manifest_evidence(analysis, metadata, manifest)
            identifier = video_processor.save_run_to_db(analysis, capture_source=str(manifest))
            for value in ("../run.mp4", str(partial), "missing.mp4"):
                rejected = {}
                video_processor._capture_manifest_evidence(rejected, {**metadata, "partial_recording": value}, manifest)
                self.assertNotIn("_partial_recording_path", rejected)
        with self.sessions() as db:
            run = db.get(Run, identifier)
            self.assertEqual(run.capture_source, str(manifest))
            self.assertEqual(run.recording_path, str(partial))
            self.assertFalse(run.needs_review)
            self.assertEqual(run.field_evidence["capture_warning"]["value"], "Video interrupted")
        self.assertEqual(partial.read_bytes(), b"retained original video")

    def test_screenshot_processing_never_opens_sibling_video_implicitly(self):
        screenshots = self.root / "screenshots"
        screenshots.mkdir()
        (self.root / "run.mp4").write_bytes(b"sibling video")
        processor = AlphaProcessor(allow_heavy_ocr=False)
        stats = {"needs_review": False, "survived": True, "combatant_eliminations": 2,
                 "runner_eliminations": 0, "crew_revives": 0, "loot_value_total": 100, "duration_seconds": 60}
        with patch.object(processor, "process_phase1", return_value=stats), \
             patch("app.alpha.highlight_detector.HighlightDetector") as detector:
            result = processor.process_run(screenshots, video_path=None)
        self.assertEqual(result["highlights"], [])
        detector.assert_not_called()

    def test_later_stat_corrections_preserve_explicit_human_report(self):
        run = Run(grade="A", summary="Automated")
        apply_run_corrections(run, {"grade": "S", "summary": "My review"})
        apply_run_corrections(run, {"runner_eliminations": 3})
        self.assertEqual((run.grade, run.summary), ("S", "My review"))

    def test_reprocessing_changed_stats_invalidates_existing_automated_report(self):
        run = Run(combatant_eliminations=2, runner_eliminations=1, kills=3,
                  grade="A", summary="Old numbers")
        apply_analysis_to_run(run, {"combatant_eliminations": 7, "runner_eliminations": 0})
        self.assertEqual(run.kills, 7)
        self.assertEqual((run.grade, run.summary), (None, None))


if __name__ == "__main__":
    unittest.main()
