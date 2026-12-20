"""Coordinate kept-recording deletion with Phase 1 ownership in disposable storage.

Only the API's transaction/file staging and the Phase 1 wrapper run here. Native
recorders, processing workers, models, and media decoders are never initialized.
"""

import json
import os
import queue
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import capture_api
from app.capture import AutoCapture
from app.database import Base
from app.models import Run


def source_key(path):
    return os.path.normcase(os.path.abspath(path))


class CaptureDeletionCoordinationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.clips = self.root / "clips"
        self.folder = self.clips / "run_fixture"
        screenshots = self.folder / "screenshots"
        screenshots.mkdir(parents=True)
        self.canonical = self.folder / "run_fixture.mp4"
        self.part = self.folder / "run_fixture_part_002.mp4"
        self.review = self.folder / "run_fixture_complete.mp4"
        self.audio = self.folder / "run_fixture_audio.wav"
        self.clip = self.folder / "clip_fixture_pvp_kill.mp4"
        self.screenshot = screenshots / "stats_1.jpg"
        self.manifest = Path(str(self.canonical) + ".segments.json")
        for path in (self.canonical, self.part, self.review, self.audio, self.clip, self.screenshot):
            path.write_bytes(("unchanged bytes: " + path.name).encode("utf-8"))
        self.manifest.write_text(json.dumps({
            "schema_version": 1,
            "segments": [{"path": self.canonical.name}, {"path": self.part.name}],
            "joined_path": self.review.name,
        }), encoding="utf-8")
        self.recording_files = {self.canonical, self.part, self.review, self.audio, self.manifest}
        self.original = {path: path.read_bytes() for path in self.recording_files | {self.clip, self.screenshot}}

        database_path = (self.root / "test.sqlite").as_posix()
        self.database = create_engine("sqlite:///" + database_path)
        self.addCleanup(self.database.dispose)
        Base.metadata.create_all(self.database)
        self.sessions = sessionmaker(bind=self.database)
        with self.sessions() as db:
            run = Run(
                recording_path=str(self.review), capture_source=str(self.canonical),
                map_name="Outpost", survived=True, kills=2,
                field_evidence={"kills": {"image_path": str(self.screenshot), "value": 2}},
            )
            db.add(run)
            db.commit()
            self.run_id = run.id

        # Avoid AutoCapture.__init__: these transitions need ownership state only.
        self.engine = object.__new__(AutoCapture)
        self.engine._recording_lock = threading.RLock()
        self.engine._p2_active_lock = threading.Lock()
        self.engine._recording_path = None
        self.engine._p1_processing = set()
        self.engine._p1_executor = self.engine._p2_executor = None
        self.engine._process_queue = queue.Queue()
        self.engine._auto_p1 = True
        self.engine._p2_processing = set()
        self.engine._dismissed_files = set()
        self.engine._p2_waiting = [(str(self.canonical), self.run_id), ("other.mp4", self.run_id + 1)]
        self.engine._p2_held = [(str(self.canonical), self.run_id), ("other.mp4", self.run_id + 1)]
        self.engine.remove_processing_item = Mock()
        self.engine._process_phase1_inner = Mock(return_value={"status": "synthetic"})

        self._patch("app.database.SessionLocal", self.sessions)
        self._patch("app.api.capture_api.CLIPS_DIR", str(self.clips))
        self._patch("app.api.capture_api._engine", self.engine)
        self.invalidate_cache = self._patch("app.api.capture_api.invalidate_clips_cache")

    def _patch(self, target, *args, **kwargs):
        handle = patch(target, *args, **kwargs)
        result = handle.start()
        self.addCleanup(handle.stop)
        return result

    def assert_recording_unchanged(self):
        self.assertEqual({path: path.read_bytes() for path in self.original}, self.original)
        with self.sessions() as db:
            run = db.get(Run, self.run_id)
            self.assertEqual(run.recording_path, str(self.review))
            self.assertEqual(run.capture_source, str(self.canonical))
        self.assertNotIn(self.canonical.name, self.engine._dismissed_files)
        self.assertEqual(self.engine._p2_waiting[0], (str(self.canonical), self.run_id))
        self.assertEqual(self.engine._p2_held[0], (str(self.canonical), self.run_id))
        self.engine.remove_processing_item.assert_not_called()
        self.invalidate_cache.assert_not_called()
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_api_success_deletes_video_family_after_commit_and_retains_evidence(self):
        # Work in another run folder must not block this recording's deletion.
        unrelated = source_key(self.clips / "other_run" / "other.stats.json")
        self.engine._p1_processing.add(unrelated)

        response = capture_api.delete_kept_recording({"run_id": self.run_id})

        self.assertEqual(json.loads(response.body), {"status": "deleted", "run_id": self.run_id})
        self.assertTrue(all(not path.exists() for path in self.recording_files))
        self.assertEqual(self.clip.read_bytes(), self.original[self.clip])
        self.assertEqual(self.screenshot.read_bytes(), self.original[self.screenshot])
        with self.sessions() as db:
            run = db.get(Run, self.run_id)
            self.assertIsNone(run.recording_path)
            self.assertEqual(run.capture_source, str(self.canonical))
            self.assertEqual((run.map_name, run.survived, run.kills), ("Outpost", True, 2))
            self.assertEqual(run.field_evidence["kills"]["image_path"], str(self.screenshot))
        self.assertIn(self.canonical.name, self.engine._dismissed_files)
        self.assertEqual(self.engine._p1_processing, {unrelated})
        self.assertEqual(self.engine._p2_waiting, [("other.mp4", self.run_id + 1)])
        self.assertEqual(self.engine._p2_held, [("other.mp4", self.run_id + 1)])
        self.engine.remove_processing_item.assert_called_once_with(self.canonical.name)
        self.invalidate_cache.assert_called_once_with()
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_api_commit_failure_restores_files_database_link_and_queue_ownership(self):
        failing_session = self.sessions()
        with patch("app.database.SessionLocal", return_value=failing_session), \
             patch.object(failing_session, "commit", side_effect=RuntimeError("simulated commit failure")):
            with self.assertRaisesRegex(RuntimeError, "simulated commit failure"):
                capture_api.delete_kept_recording({"run_id": self.run_id})

        self.assert_recording_unchanged()

    def test_active_phase_one_sources_anywhere_in_the_same_run_folder_block_deletion(self):
        for source in (self.canonical, self.part, self.review, self.folder / "run_fixture.stats.json"):
            with self.subTest(source=source.name):
                key = source_key(source)
                self.engine._p1_processing = {key}
                with self.assertRaises(HTTPException) as raised:
                    capture_api.delete_kept_recording({"run_id": self.run_id})
                self.assertEqual(raised.exception.status_code, 409)
                self.assertIn("stats", raised.exception.detail.lower())
                self.assertEqual(self.engine._p1_processing, {key})
                self.assert_recording_unchanged()

    def test_active_phase_two_source_blocks_deletion_before_any_files_move(self):
        key = (source_key(self.canonical), self.run_id)
        self.engine._p2_processing.add(key)

        with self.assertRaises(HTTPException) as raised:
            capture_api.delete_kept_recording({"run_id": self.run_id})

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.engine._p2_processing, {key})
        self.assert_recording_unchanged()

    def test_active_capture_in_the_same_folder_blocks_deletion(self):
        self.engine._recording_path = str(self.part)

        with self.assertRaises(HTTPException) as raised:
            capture_api.delete_kept_recording({"run_id": self.run_id})

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("active", raised.exception.detail.lower())
        self.assert_recording_unchanged()

    def test_phase_one_wrapper_registers_source_before_work_and_releases_after_success(self):
        key = source_key(self.canonical)
        expected = {"status": "synthetic"}

        def process(filepath):
            self.assertEqual(filepath, str(self.canonical))
            self.assertEqual(self.engine._p1_processing, {key})
            # This checks the real endpoint against the wrapper's live registration.
            with self.assertRaises(HTTPException) as raised:
                capture_api.delete_kept_recording({"run_id": self.run_id})
            self.assertEqual(raised.exception.status_code, 409)
            return expected

        self.engine._process_phase1_inner.side_effect = process

        result = self.engine._process_phase1(str(self.canonical))

        self.assertIs(result, expected)
        self.assertEqual(self.engine._p1_processing, set())
        self.engine._process_phase1_inner.assert_called_once_with(str(self.canonical))
        self.assert_recording_unchanged()

    def test_phase_one_wrapper_releases_ownership_after_processor_exception(self):
        self.engine._process_phase1_inner.side_effect = RuntimeError("synthetic extraction failure")

        with self.assertRaisesRegex(RuntimeError, "synthetic extraction failure"):
            self.engine._process_phase1(str(self.canonical))

        self.assertEqual(self.engine._p1_processing, set())
        self.engine._process_phase1_inner.assert_called_once_with(str(self.canonical))

    def test_phase_one_wrapper_deduplicates_normalized_source_without_removing_owner(self):
        key = source_key(self.canonical)
        self.engine._p1_processing.add(key)
        alias = os.path.join(str(self.folder), ".", self.canonical.name)

        self.assertIsNone(self.engine._process_phase1(alias))

        self.engine._process_phase1_inner.assert_not_called()
        self.assertEqual(self.engine._p1_processing, {key})

    def test_phase_one_wrapper_skips_dismissed_source_without_processing(self):
        self.engine._dismissed_files.add(self.canonical.name)

        self.assertIsNone(self.engine._process_phase1(str(self.canonical)))

        self.engine._process_phase1_inner.assert_not_called()
        self.assertEqual(self.engine._p1_processing, set())


if __name__ == "__main__":
    unittest.main()
