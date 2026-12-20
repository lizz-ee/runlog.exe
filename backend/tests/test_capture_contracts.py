"""Regressions for live detection and recorder/settings integration boundaries."""

import base64
import json
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from app.api import capture_api, settings_api
from app.detection import ocr
from app.rust_recorder import RustRecorder
from app.video_processor import _extract_json
from app.capture import AutoCapture


class CaptureContractTests(unittest.TestCase):
    def test_lobby_backlog_stays_queued_through_a_match_and_resumes_once(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            engine._running = True
            engine._p1_executor = executor
            first = threading.Event()
            release = threading.Event()
            protected = threading.Event()
            done = threading.Event()
            work = ["old-run-A", "old-run-B", "old-run-C"]
            reads = []
            gate = engine._processing_gate_active

            def observing_gate(phase="p2"):
                blocked = gate(phase)
                if blocked:
                    protected.set()
                return blocked

            def process(path):
                reads.append(path)
                if path == work[0]:
                    first.set()
                    release.wait(5)
                if len(reads) == len(work):
                    done.set()

            engine._processing_gate_active = observing_gate
            engine._process_phase1_inner = process
            for path in work:
                engine._process_queue.put(path)
            thread = threading.Thread(target=engine._dispatcher_loop, args=(1,))
            thread.start()
            try:
                self.assertTrue(first.wait(3))
                engine._recording = True
                release.set()
                self.assertTrue(protected.wait(3))
                self.assertEqual(engine.get_status()["queue_size"], 2)
                self.assertEqual(reads, work[:1])
                engine._recording = False
                self.assertTrue(done.wait(4))
                self.assertEqual(reads, work)
            finally:
                release.set()
                engine._running = False
                thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_p1_worker_rechecks_game_guard_and_auto_phase_after_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            engine._running = True
            engine._processing_guard_mode = "game"
            engine._game_process_running = True
            engine._process_phase1_inner = Mock()
            engine._run_queued_phase1("old")
            self.assertEqual(engine._process_queue.get_nowait(), "old")
            engine._game_process_running = False
            engine._auto_p1 = False
            engine._run_queued_phase1("old")
            self.assertEqual(engine._process_queue.get_nowait(), "old")
            engine._process_phase1_inner.assert_not_called()
            engine._auto_p1 = True
            engine._recording = True
            engine._processing_guard_mode = "off"
            engine._run_queued_phase1("old")
            engine._process_phase1_inner.assert_called_once_with("old")
            self.assertTrue(engine._process_queue.empty())

    def test_guarded_startup_queues_video_without_probing_or_decoding_its_thumbnail(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            engine._processing_guard_mode = "game"
            run = Path(engine.clips_dir) / "run_20260322_112611"
            run.mkdir()
            asset = run / (run.name + ".mp4")
            with asset.open("wb") as stream:
                stream.truncate(1024 * 1024)
            with patch("app.database.SessionLocal", side_effect=RuntimeError("no saved run")), \
                    patch("app.capture.subprocess.run") as probe, patch.object(engine, "_generate_thumbnail") as thumb:
                engine._resume_unprocessed()
                engine._generate_recording_assets(str(asset))
            probe.assert_not_called()
            thumb.assert_not_called()
            self.assertEqual(engine._process_queue.get_nowait(), str(asset))
            self.assertIsNone(engine._processing_items[0]["duration_seconds"])

    def test_optional_version_check_can_be_unavailable_without_http_failure(self):
        from app import ai_client
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertIsNone(ai_client.cli_latest_version())
            self.assertEqual(settings_api.cli_latest_version_endpoint(), {"latest": None, "available": False})

    @unittest.skipUnless(os.name == "nt", "Windows process snapshot API")
    def test_native_process_lookup_finds_python_and_rejects_missing_image(self):
        from app.wasapi_loopback import find_process_id
        self.assertIsNotNone(find_process_id(os.path.basename(sys.executable)))
        self.assertIsNone(find_process_id("runlog-nonexistent-fixture-process.exe"))

    def test_low_resource_guard_detects_game_before_native_first_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            engine._processing_guard_mode = "game"
            self.assertIsNone(engine._recorder.window_name)
            with patch("app.wasapi_loopback.find_process_id", return_value=123) as lookup:
                engine._refresh_game_process_state()
                self.assertTrue(engine._processing_gate_active("p1"))
                self.assertTrue(engine._processing_gate_active("p2"))
            lookup.assert_called_once()

    def test_status_and_settings_remain_responsive_during_background_process_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            engine._processing_guard_mode = "game"
            engine._broadcast_status = Mock()
            entered = threading.Event()
            release = threading.Event()

            def slow_probe(_name):
                entered.set()
                release.wait(2)
                return None

            with patch("app.wasapi_loopback.find_process_id", side_effect=slow_probe):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    probe = executor.submit(engine._refresh_game_process_state)
                    self.assertTrue(entered.wait(1))
                    try:
                        status = executor.submit(engine.set_processing_guard_mode, "game").result(timeout=1)
                        self.assertTrue(status["processing_paused_for_game"])
                    finally:
                        release.set()
                    probe.result(timeout=2)
            self.assertFalse(engine._heavy_processing_blocked_by_game())

    def test_green_scene_without_outcome_text_cannot_finish_run(self):
        image = Image.new("RGB", (200, 80), (180, 240, 80))
        with patch.object(ocr, "_ocr_pil", return_value=""):
            self.assertIsNone(ocr.detect_game_state({"endgame": image, "deploy": image}, "endgame"))

    def test_live_stat_labels_do_not_declare_a_death(self):
        image = Image.new("RGB", (200, 80))
        with patch.object(ocr, "_ocr_pil", return_value="Combatant Eliminations Runner Eliminations"):
            self.assertIsNone(ocr.detect_game_state({"deploy": image}, "postgame"))

    def test_kill_feed_requires_actor_text_and_an_exact_elimination_verb(self):
        image = Image.new("RGB", (200, 80))
        with patch.object(ocr, "_ocr_pil", return_value="COMBATANT ELIMINATIONS 5\nELIMINATED\nALPHA ELIMINATED BRAVO"):
            self.assertEqual(ocr.detect_kill_feed(image), ["ALPHA ELIMINATED BRAVO"])

    def test_json_braces_in_a_narrative_are_parsed_as_string_content(self):
        expected = {"survived": True, "summary": "The sign said {exfil, then escape \\\"now\\\"."}
        response = "Result follows\n" + json.dumps(expected) + "\nComplete."
        self.assertEqual(_extract_json(response), expected)

    def test_preview_frame_cannot_acknowledge_native_resolution_request(self):
        recorder = RustRecorder()
        payload = base64.b64encode(b"test-jpeg").decode()
        recorder._handle_event({"event": "frame", "jpeg_base64": payload, "full_resolution": False})
        self.assertEqual(recorder.get_latest_frame(), (b"test-jpeg", 1))
        self.assertEqual(recorder.get_latest_native_frame(), (None, 0))
        recorder._handle_event({"event": "frame", "jpeg_base64": payload, "full_resolution": True})
        self.assertEqual(recorder.get_latest_native_frame(), (b"test-jpeg", 1))

    def test_capture_mode_change_defers_native_restart_until_capture_finishes(self):
        engine = SimpleNamespace(
            _recording=True,
            _recorder=SimpleNamespace(is_running=True, recording=False, fps_restart_pending=False),
            restart_recorder=Mock(),
        )
        with patch.object(capture_api, "_engine", engine), \
                patch.object(settings_api, "_load_settings", return_value={}), \
                patch.object(settings_api, "_save_settings"):
            result = settings_api.update_config(settings_api.ConfigUpdate(key="capture_mode", value="stats"))
        self.assertTrue(engine._recorder.fps_restart_pending)
        engine.restart_recorder.assert_not_called()
        self.assertIsNotNone(result["note"])

    def test_capture_mode_change_restarts_idle_native_capture(self):
        engine = SimpleNamespace(
            _recording=False,
            _recorder=SimpleNamespace(is_running=True, recording=False),
            restart_recorder=Mock(),
        )
        with patch.object(capture_api, "_engine", engine), \
                patch.object(settings_api, "_load_settings", return_value={}), \
                patch.object(settings_api, "_save_settings"):
            settings_api.update_config(settings_api.ConfigUpdate(key="capture_mode", value="video"))
        engine.restart_recorder.assert_called_once()


if __name__ == "__main__":
    unittest.main()
