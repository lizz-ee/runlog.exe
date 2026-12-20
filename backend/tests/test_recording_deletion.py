"""Full recording deletion retains screenshots and rolls back interrupted changes."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from fastapi import HTTPException

from app.api import capture_api


class RecordingDeletionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.folder = Path(self.directory.name)
        self.canonical = self.folder / "run_fixture.mp4"
        self.part = self.folder / "run_fixture_part_002.mp4"
        self.review = self.folder / "run_fixture_complete.mp4"
        self.wave = self.folder / "run_fixture_audio.wav"
        self.retained = [self.folder / "clip_001.mp4", self.folder / "stats.jpg"]
        for path in [self.canonical, self.part, self.review, self.wave, *self.retained]:
            path.write_bytes(path.name.encode())
        self.manifest = Path(str(self.canonical) + ".segments.json")
        self.manifest.write_text(json.dumps({
            "segments": [{"path": self.canonical.name}, {"path": self.part.name}],
            "joined_path": self.review.name,
        }), encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def test_deletes_complete_family_and_keeps_clips_and_screenshots(self):
        recovery = Path(str(self.wave) + ".recovery.json")
        recovery.write_text("{}", encoding="utf-8")
        warning = Path(str(self.canonical) + ".audio-recovery.json")
        warning.write_text('{"status":"recovered"}', encoding="utf-8")
        paths = capture_api._full_recording_files(self.canonical, self.review)
        with capture_api._staged_recording_deletion(paths, self.folder):
            self.assertFalse(self.canonical.exists())
            self.assertFalse(self.part.exists())
            self.assertFalse(self.review.exists())
        for path in [self.canonical, self.part, self.review, self.wave, recovery, warning, self.manifest]:
            self.assertFalse(path.exists())
        self.assertTrue(all(path.exists() for path in self.retained))
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_commit_failure_restores_exact_file_bytes(self):
        paths = capture_api._full_recording_files(self.canonical, self.review)
        original = {path: path.read_bytes() for path in paths if path.exists()}
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            with capture_api._staged_recording_deletion(paths, self.folder):
                raise RuntimeError("commit failed")
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_busy_file_restores_prior_moves_before_returning_conflict(self):
        original_replace = Path.replace
        calls = []

        def replace(path, destination):
            if path == self.part:
                raise PermissionError("playback owns this file")
            calls.append(path)
            return original_replace(path, destination)

        with patch.object(Path, "replace", replace), self.assertRaises(HTTPException) as raised:
            with capture_api._staged_recording_deletion({self.canonical, self.part}, self.folder):
                self.fail("A busy recording must not commit")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn(self.canonical, calls)
        self.assertEqual(self.canonical.read_bytes(), self.canonical.name.encode())
        self.assertEqual(self.part.read_bytes(), self.part.name.encode())

    def test_live_audio_or_unowned_review_is_rejected_before_mutation(self):
        marker = Path(str(self.wave) + ".recording")
        marker.write_text("active", encoding="utf-8")
        with self.assertRaises(HTTPException) as raised:
            capture_api._full_recording_files(self.canonical, self.review)
        self.assertEqual(raised.exception.status_code, 409)
        marker.unlink()
        with self.assertRaises(HTTPException) as raised:
            capture_api._full_recording_files(self.canonical, self.retained[0])
        self.assertEqual(raised.exception.status_code, 400)
        self.assertTrue(all(path.exists() for path in self.retained))

    def test_manifest_cannot_claim_a_sibling_folder(self):
        self.manifest.write_text(json.dumps({"segments": [{"path": "../other.mp4"}]}), encoding="utf-8")
        with self.assertRaises(HTTPException) as raised:
            capture_api._full_recording_files(self.canonical, self.review)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertTrue(self.canonical.exists())

    def test_manifest_requires_a_json_object_and_valid_segment_collection(self):
        for metadata in (None, [], "text", 3, {"segments": None}, {"segments": {}}, {"segments": [None]}):
            with self.subTest(metadata=metadata):
                self.manifest.write_text(json.dumps(metadata), encoding="utf-8")
                with self.assertRaises(HTTPException) as raised:
                    capture_api._full_recording_files(self.canonical, self.review)
                self.assertEqual(raised.exception.status_code, 409)
                self.assertTrue(self.canonical.exists())
                self.assertTrue(self.review.exists())

    def endpoint(self, run, *, unlink=None):
        db = Mock()
        db.query.return_value.filter.return_value.first.return_value = run
        with patch.object(capture_api, "CLIPS_DIR", str(self.folder)), \
             patch.object(capture_api, "_engine", None), \
             patch("app.database.SessionLocal", return_value=db):
            if unlink is None:
                response = capture_api.delete_kept_recording({"run_id": run.id})
            else:
                with patch.object(Path, "unlink", unlink):
                    response = capture_api.delete_kept_recording({"run_id": run.id})
        return json.loads(response.body), db

    def pending_deletion(self, *, legacy=False):
        run = SimpleNamespace(id=7, recording_path=str(self.canonical if legacy else self.review),
                              capture_source=None if legacy else str(self.canonical))
        original_unlink = Path.unlink

        def busy(path, *args, **kwargs):
            if path.parent.name.startswith(".runlog-delete-") and path.name == self.part.name:
                raise PermissionError("File became locked after staging")
            return original_unlink(path, *args, **kwargs)

        result, db = self.endpoint(run, unlink=busy)
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertTrue(result["retryable"])
        self.assertIsNone(run.recording_path)
        db.commit.assert_called_once()
        ticket = self.folder / ".runlog-delete-7.json"
        self.assertTrue(ticket.exists())
        return run, ticket

    def test_postcommit_failure_can_retry_same_endpoint_after_database_path_is_cleared(self):
        run, ticket = self.pending_deletion()
        self.assertTrue(all(path.exists() for path in self.retained))
        result, db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")
        self.assertIsNone(run.recording_path)
        db.commit.assert_not_called()
        self.assertFalse(ticket.exists())
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))
        self.assertTrue(all(path.exists() for path in self.retained))

    def test_legacy_run_without_capture_source_can_retry_from_its_owned_ticket(self):
        run, ticket = self.pending_deletion(legacy=True)
        self.assertIsNone(run.capture_source)
        self.assertIsNone(run.recording_path)
        result, _db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")
        self.assertFalse(ticket.exists())
        self.assertTrue(all(path.exists() for path in self.retained))

    def test_pending_cleanup_uses_owned_run_subfolder_paths_relative_to_clips_root(self):
        run_dir = self.folder / "run_fixture"
        run_dir.mkdir()
        for name in ("canonical", "part", "review", "wave", "manifest"):
            source = getattr(self, name)
            destination = run_dir / source.name
            source.replace(destination)
            setattr(self, name, destination)
        self.retained = [path.replace(run_dir / path.name) for path in self.retained]
        run, ticket = self.pending_deletion()
        metadata = json.loads(ticket.read_text())
        self.assertEqual(metadata["canonical"], "run_fixture/run_fixture.mp4")
        self.assertTrue(metadata["staging"].startswith("run_fixture/.runlog-delete-"))
        result, _db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")
        self.assertTrue(all(path.exists() for path in self.retained))
        self.assertFalse(ticket.exists())
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_retry_also_finishes_when_only_ticket_cleanup_previously_failed(self):
        run = SimpleNamespace(id=7, recording_path=str(self.review), capture_source=str(self.canonical))
        ticket = self.folder / ".runlog-delete-7.json"
        original_unlink = Path.unlink

        def busy_ticket(path, *args, **kwargs):
            if path == ticket:
                raise PermissionError("Ticket temporarily locked")
            return original_unlink(path, *args, **kwargs)

        result, _db = self.endpoint(run, unlink=busy_ticket)
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertIsNone(run.recording_path)
        self.assertTrue(ticket.exists())
        self.assertFalse([path for path in self.folder.glob(".runlog-delete-*") if path.is_dir()])
        result, _db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")
        self.assertFalse(ticket.exists())

    def test_retry_ticket_cannot_claim_other_runs_paths_or_screenshot_files(self):
        run, ticket = self.pending_deletion()
        metadata = json.loads(ticket.read_text())
        attempts = [dict(metadata, run_id=8), dict(metadata, staging="../outside"),
                    dict(metadata, files=["stats.jpg"]), dict(metadata, files=["../stats.jpg"]), []]
        for value in attempts:
            with self.subTest(value=value):
                ticket.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(HTTPException) as raised:
                    self.endpoint(run)
                self.assertEqual(raised.exception.status_code, 409)
                self.assertTrue(all(path.exists() for path in self.retained))
        ticket.write_text(json.dumps(metadata), encoding="utf-8")
        result, _db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")

    def test_retry_rejects_unowned_files_added_inside_its_staging_folder(self):
        run, ticket = self.pending_deletion()
        metadata = json.loads(ticket.read_text())
        unrelated = self.folder / metadata["staging"] / "clip_999.mp4"
        unrelated.write_bytes(b"Keep this unrelated clip")
        with self.assertRaises(HTTPException) as raised:
            self.endpoint(run)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(unrelated.read_bytes(), b"Keep this unrelated clip")

    def test_without_a_run_ticket_arbitrary_staging_folders_are_never_deleted(self):
        unrelated = self.folder / ".runlog-delete-12345678"
        unrelated.mkdir()
        protected = unrelated / self.canonical.name
        protected.write_bytes(b"Unclaimed data")
        run = SimpleNamespace(id=7, recording_path=None, capture_source=str(self.canonical))
        with self.assertRaises(HTTPException) as raised:
            self.endpoint(run)
        self.assertEqual(raised.exception.status_code, 404)
        self.assertEqual(protected.read_bytes(), b"Unclaimed data")

    def test_windows_readonly_is_rejected_before_any_staging_move(self):
        original_stat = Path.stat

        def readonly(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == self.part:
                return SimpleNamespace(st_file_attributes=1, st_mode=result.st_mode, st_size=result.st_size)
            return result

        with patch.object(Path, "stat", readonly), self.assertRaises(HTTPException) as raised:
            with capture_api._staged_recording_deletion({self.canonical, self.part}, self.folder):
                self.fail("Readonly files must be rejected before staging")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertTrue(self.canonical.exists())
        self.assertTrue(self.part.exists())
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def test_failed_commit_restores_files_and_removes_owned_retry_ticket(self):
        paths = capture_api._full_recording_files(self.canonical, self.review)
        original = {path: path.read_bytes() for path in paths if path.exists()}
        with patch.object(capture_api, "CLIPS_DIR", str(self.folder)), \
             self.assertRaisesRegex(RuntimeError, "commit failed"):
            with capture_api._staged_recording_deletion(paths, self.folder, run_id=7, canonical=self.canonical):
                raise RuntimeError("commit failed")
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        self.assertFalse(list(self.folder.glob(".runlog-delete-*")))

    def pending_ids(self, folder=None):
        with patch.object(capture_api, "CLIPS_DIR", str(folder or self.folder)):
            return json.loads(capture_api.get_pending_recording_cleanups().body)

    def test_cleanup_pending_endpoint_lists_valid_owned_tickets_and_skips_forged_metadata(self):
        _run, ticket = self.pending_deletion()
        metadata = json.loads(ticket.read_text())
        (self.folder / ".runlog-delete-8.json").write_text(json.dumps(dict(metadata, run_id=7)))
        (self.folder / ".runlog-delete-9.json").write_text(json.dumps(dict(metadata, run_id=9, files=["stats.jpg"])))
        (self.folder / ".runlog-delete-10.json").write_text("{")
        (self.folder / ".runlog-delete-0.json").write_text(json.dumps(dict(metadata, run_id=0)))
        (self.folder / ".runlog-delete-11.json").write_text("[]")
        before = {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}
        self.assertEqual(self.pending_ids(), {"run_ids": [7]})
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_cleanup_pending_endpoint_updates_after_successful_retry_with_null_recording_path(self):
        run, _ticket = self.pending_deletion()
        self.assertIsNone(run.recording_path)
        self.assertEqual(self.pending_ids(), {"run_ids": [7]})
        result, _db = self.endpoint(run)
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(self.pending_ids(), {"run_ids": []})

    def test_cleanup_pending_endpoint_does_not_scan_unclaimed_folders_or_create_storage(self):
        unclaimed = self.folder / ".runlog-delete-12345678"
        unclaimed.mkdir()
        protected = unclaimed / ".runlog-delete-7.json"
        protected.write_bytes(b"Unclaimed data")
        with patch.object(capture_api, "_load_pending_recording_deletion") as load:
            self.assertEqual(self.pending_ids(), {"run_ids": []})
            load.assert_not_called()
        self.assertEqual(protected.read_bytes(), b"Unclaimed data")
        absent = self.folder / "missing-storage"
        self.assertEqual(self.pending_ids(absent), {"run_ids": []})
        self.assertFalse(absent.exists())


if __name__ == "__main__":
    unittest.main()
