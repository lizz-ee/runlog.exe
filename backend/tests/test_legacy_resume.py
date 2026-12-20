"""Legacy saved reports do not trigger unsolicited Phase 2 work on startup."""

import json
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.capture import AutoCapture
from app.database import Base
from app.models import Run


class LegacyResumeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        with patch("app.capture.RustRecorder"), patch("app.capture.AudioSidecarRecorder"):
            self.capture = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        self.capture._running = True
        self.capture._broadcast_status = Mock()
        self.capture._add_processing_item = Mock()
        self.capture._submit_phase2 = Mock()
        self.capture._auto_save_recording = Mock()
        self.source = Path(self.capture.clips_dir) / "run_20260101_000000" / "run_20260101_000000.mp4"
        self.source.parent.mkdir()
        with self.source.open("wb") as stream:
            stream.truncate(1024 * 1024)
        self.database = create_engine("sqlite://")
        self.addCleanup(self.database.dispose)
        Base.metadata.create_all(self.database)
        self.sessions = sessionmaker(bind=self.database)
        with self.sessions() as db:
            run = Run(recording_path=str(self.source), capture_source=str(self.source),
                      profile_version=None, grade="A", summary="A legacy report the user chose to keep")
            db.add(run)
            db.commit()
            self.identifier = run.id
        Path(str(self.source) + ".p1done").write_text(str(self.identifier), encoding="utf-8")
        session_patch = patch("app.database.SessionLocal", self.sessions)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        probe_patch = patch("app.capture.subprocess.run", return_value=SimpleNamespace(stdout="120"))
        self.probe = probe_patch.start()
        self.addCleanup(probe_patch.stop)

    def test_nonempty_legacy_summary_with_stale_p1_and_no_p2_marker_is_not_auto_resumed(self):
        self.assertTrue(Path(str(self.source) + ".p1done").exists())
        self.assertFalse(Path(str(self.source) + ".p2done").exists())

        self.capture._resume_unprocessed()

        self.capture._submit_phase2.assert_not_called()
        self.capture._add_processing_item.assert_not_called()
        self.capture._auto_save_recording.assert_not_called()
        self.probe.assert_not_called()
        self.assertTrue(self.capture._process_queue.empty())
        self.assertEqual(self.capture.resumed_count, 0)
        with self.sessions() as db:
            run = db.get(Run, self.identifier)
            self.assertEqual(run.summary, "A legacy report the user chose to keep")
            self.assertIsNone(run.field_overrides)
            self.assertIsNone(run.profile_version)

    def test_explicit_reprocess_marker_still_queues_legacy_summary_capture(self):
        marker = Path(str(self.source) + ".reprocess")
        marker.write_text(json.dumps({"run_id": self.identifier}), encoding="utf-8")

        self.capture._resume_unprocessed()

        self.capture._add_processing_item.assert_called_once_with(str(self.source), 0, skip_thumbnail=True)
        self.assertEqual(self.capture._process_queue.get_nowait(), str(self.source))
        self.assertTrue(self.capture._process_queue.empty())
        self.assertEqual(self.capture.resumed_count, 1)
        self.assertTrue(marker.exists())
        self.capture._submit_phase2.assert_not_called()
        self.probe.assert_not_called()

    def test_versioned_report_with_invalid_fingerprint_still_resumes_phase_two(self):
        with self.sessions() as db:
            db.get(Run, self.identifier).profile_version = "2026.11.2"
            db.commit()
        Path(str(self.source) + ".p2done").write_text(json.dumps({
            "run_id": self.identifier, "recording_path": str(self.source), "stats_fingerprint": "outdated",
        }), encoding="utf-8")

        self.capture._resume_unprocessed()

        self.capture._submit_phase2.assert_called_once_with(str(self.source), self.identifier)
        self.capture._add_processing_item.assert_called_once_with(str(self.source), 120.0, skip_thumbnail=False)
        self.assertEqual(self.capture.resumed_count, 1)

    def test_explicit_phase_two_request_for_legacy_report_is_still_held_for_manual_execution(self):
        self.capture._auto_p2 = False
        self.capture._update_processing_item = Mock()

        AutoCapture._submit_phase2(self.capture, str(self.source), self.identifier)

        self.assertEqual(self.capture._p2_held, [(str(self.source), self.identifier)])
        self.assertEqual(self.capture._p2_waiting, [])
        self.capture._update_processing_item.assert_called_once_with(
            str(self.source), "phase1_done", run_id=self.identifier, detail=None)

    def test_legacy_report_found_only_by_marker_id_is_skipped_without_relinking_or_auto_save(self):
        for prior_path in (None, str(self.root / "old_recording_name.mp4")):
            with self.subTest(prior_path=prior_path):
                with self.sessions() as db:
                    run = db.get(Run, self.identifier)
                    run.recording_path = prior_path
                    run.capture_source = None
                    run.date = datetime(2020, 1, 1)
                    db.commit()

                self.capture._resume_unprocessed()

                self.capture._submit_phase2.assert_not_called()
                self.capture._auto_save_recording.assert_not_called()
                self.capture._add_processing_item.assert_not_called()
                self.probe.assert_not_called()
                self.assertTrue(self.capture._process_queue.empty())
                self.assertEqual(self.capture.resumed_count, 0)
                with self.sessions() as db:
                    run = db.get(Run, self.identifier)
                    self.assertEqual(run.recording_path, prior_path)
                    self.assertIsNone(run.capture_source)
                    self.assertEqual(run.summary, "A legacy report the user chose to keep")
                    self.assertIsNone(run.field_overrides)

    def test_versioned_completed_report_found_by_marker_id_keeps_existing_auto_save_behavior(self):
        from app.video_processor import _phase2_stats_fingerprint
        with self.sessions() as db:
            run = db.get(Run, self.identifier)
            run.recording_path = str(self.root / "old_recording_name.mp4")
            run.capture_source = None
            run.date = datetime(2020, 1, 1)
            run.profile_version = "2026.11.2"
            db.commit()
            fingerprint = _phase2_stats_fingerprint(run)
        Path(str(self.source) + ".p2done").write_text(json.dumps({
            "run_id": self.identifier, "recording_path": str(self.source), "stats_fingerprint": fingerprint,
        }), encoding="utf-8")

        self.capture._resume_unprocessed()

        self.capture._auto_save_recording.assert_called_once_with(str(self.source), self.identifier)
        self.capture._submit_phase2.assert_not_called()
        self.capture._add_processing_item.assert_not_called()
        self.probe.assert_not_called()
        self.assertTrue(self.capture._process_queue.empty())


if __name__ == "__main__":
    unittest.main()
