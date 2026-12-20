"""Resume integration uses temporary evidence plus mocked media/database calls."""

import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.capture import AutoCapture
from app import recording_media


class ResumeAudioRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.engine = self.make_engine()
        self.run_dir = Path(self.engine.clips_dir) / "run_20260101_000000"
        self.run_dir.mkdir()
        self.video = self.run_dir / (self.run_dir.name + ".mp4")
        self.audio = Path(recording_media.sidecar_audio_path(str(self.video)))
        self.marker = Path(str(self.audio) + ".recording")
        self.marker.write_text('{"owner_pid": 987654, "owner_created_at": "windows:old"}')

    def tearDown(self):
        self.directory.cleanup()

    def make_engine(self):
        engine = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        engine._broadcast_status = Mock()
        engine._generate_thumbnail = Mock()
        engine._auto_save_recording = Mock()
        engine._submit_phase2 = Mock()
        return engine

    def make_video(self):
        with self.video.open("wb") as stream:
            stream.truncate(2 * 1024 * 1024)

    def resume(self, result, engine=None, completed=False):
        target = engine or self.engine
        db = Mock()
        db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
            profile_version="test", summary="Ready" if completed else None)
        with patch("app.recording_media.reconcile_audio_marker", return_value=result) as reconcile, \
             patch("app.database.SessionLocal", return_value=db), \
             patch.object(target, "_completed_phase2", return_value=completed), \
             patch("app.capture.subprocess.run", return_value=SimpleNamespace(stdout="10", returncode=0)):
            target._resume_unprocessed()
        return reconcile

    def test_live_writer_inventory_includes_path_even_when_active_status_is_false(self):
        self.make_video()
        self.engine._audio = SimpleNamespace(
            _lock=threading.Lock(), _thread=SimpleNamespace(is_alive=lambda: True),
            status=SimpleNamespace(active=False, path=str(self.audio)))
        original = self.marker.read_bytes()
        reconcile = self.resume({"status": "active", "audio_path": str(self.audio)})
        reconcile.assert_called_once_with(str(self.video), active_audio_paths={str(self.audio)})
        self.assertEqual(self.marker.read_bytes(), original)
        self.assertNotIn("allow_legacy_recovery", reconcile.call_args.kwargs)
        self.assertEqual(self.engine._processing_items[0]["audio_recovery"]["status"], "active")

    def test_unknown_thread_path_does_not_attest_that_current_process_has_no_writer(self):
        self.make_video()
        self.engine._audio = SimpleNamespace(
            _lock=threading.Lock(), _thread=SimpleNamespace(is_alive=lambda: True),
            status=SimpleNamespace(active=False, path=None))
        reconcile = self.resume({"status": "unknown_owner", "audio_path": str(self.audio)})
        reconcile.assert_called_once_with(str(self.video), active_audio_paths=None)
        self.assertTrue(self.marker.exists())
        self.assertIn("ownership could not be verified", self.engine._processing_items[0]["capture_warning"])

    def test_orphan_is_checked_without_mp4_before_stats_resume_and_warning_is_retained(self):
        manifest = self.run_dir / (self.run_dir.name + ".stats.json")
        manifest.write_text(json.dumps({"state": "capturing", "duration_seconds": 12,
                                        "capture_warning": "Video interrupted"}))
        warning = "Capture ended before any audio samples were saved"
        reconcile = self.resume({"status": "audio_off", "audio_path": str(self.audio), "warning": warning})
        reconcile.assert_called_once_with(str(self.video), active_audio_paths=set())
        self.assertEqual(self.engine._process_queue.get_nowait(), str(manifest))
        metadata = json.loads(manifest.read_text())
        self.assertEqual(metadata["state"], "complete")
        self.assertIn("Video interrupted", metadata["capture_warning"])
        self.assertIn(warning, metadata["capture_warning"])
        self.assertEqual(metadata["audio_recovery"]["status"], "audio_off")
        recovery = json.loads(Path(str(self.video) + ".audio-recovery.json").read_text())
        self.assertEqual(recovery["warning"], warning)

    def test_reconciliation_precedes_reprocess_and_completed_video_shortcuts(self):
        self.make_video()
        reprocess = Path(str(self.video) + ".reprocess")
        reprocess.write_text('{"run_id": 1}')
        reconcile = self.resume({"status": "recovered", "audio_path": str(self.audio), "warning": "Recovered clock"})
        reconcile.assert_called_once()
        self.assertEqual(self.engine._process_queue.get_nowait(), str(self.video))
        reprocess.unlink()
        other = self.make_engine()
        reconcile = self.resume({"status": "unknown_owner", "audio_path": str(self.audio)}, engine=other, completed=True)
        reconcile.assert_called_once()
        self.assertTrue(other._process_queue.empty())
        self.assertTrue(self.marker.exists())

    def test_successful_recovery_warning_survives_a_later_resume_without_marker(self):
        self.make_video()
        self.resume({"status": "recovered", "audio_path": str(self.audio),
                     "warning": "Audio recovered after interruption", "usable_for_mux": True})
        self.marker.unlink()
        other = self.make_engine()
        reconcile = self.resume({"status": "absent"}, engine=other)
        reconcile.assert_not_called()
        self.assertEqual(other._processing_items[0]["capture_warning"], "Audio recovered after interruption")
        self.assertEqual(other._processing_items[0]["audio_recovery"]["status"], "recovered")

    def test_run_directory_resolving_outside_storage_is_not_reconciled(self):
        outside = self.root / "outside"
        outside.mkdir()
        resolve = Path.resolve

        def resolved(path, *args, **kwargs):
            if str(path) == str(self.run_dir):
                return outside
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", autospec=True, side_effect=resolved):
            reconcile = self.resume({"status": "recovered"})
        reconcile.assert_not_called()
        self.assertTrue(self.marker.exists())
        self.assertTrue(self.engine._process_queue.empty())


if __name__ == "__main__":
    unittest.main()
