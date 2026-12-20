"""Input liveness uses IPC receipt clocks without hardware, scans, or restarts."""

import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, PropertyMock, patch

from app.capture import AutoCapture
from app.rust_recorder import RustRecorder


def payload(event="frame", *, captured_at=1.0):
    encoded = base64.b64encode(b"synthetic JPEG payload").decode("ascii")
    key = "jpeg_base64" if event == "frame" else "lobby"
    return {"event": event, key: encoded, "captured_at": captured_at, "width": 3840, "height": 2160}


class CaptureInputHealthTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.recorder = RustRecorder()
        self.process = SimpleNamespace(pid=7, poll=Mock(return_value=None), wait=Mock())
        self.recorder._proc = self.process
        self.recorder._running = True
        self.recorder._send_command = Mock(return_value=True)
        audio = SimpleNamespace(active=False, path=None, error=None)
        root = Path(self.directory.name)
        with patch("app.capture.RustRecorder", return_value=self.recorder), \
             patch("app.capture.AudioSidecarRecorder", return_value=audio):
            self.engine = AutoCapture(str(root / "recordings"), str(root / "clips"))
        self.engine._running = True
        self.engine._processing_guard_mode = "off"
        self.engine._broadcast_status = Mock()
        self.clock = 100.0
        clock_patch = patch("app.capture.time.monotonic", side_effect=lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        profile_patch = patch("app.capture.get_game_profile", return_value={"id": "marathon", "version": "test"})
        profile_patch.start()
        self.addCleanup(profile_patch.stop)

    def ready(self):
        self.recorder._handle_event({"event": "ready", "window": "Marathon", "width": 3840, "height": 2160})

    def test_ready_only_updates_receipt_time_without_speculative_frame_requests(self):
        before = self.engine.get_status()
        self.assertEqual(before["capture_input_health"], "waiting_for_game")
        self.ready()
        self.assertEqual(self.recorder.ready_received_at, 100.0)
        self.assertIsNone(self.recorder.last_payload_received_at)
        for _ in range(3):
            status = self.engine.get_status()
            self.assertEqual(status["capture_input_health"], "awaiting_frames")
            self.assertIsNone(status["capture_frame_age"])
            self.assertIsNone(status["capture_error"])
        self.recorder._send_command.assert_not_called()

        self.recorder._handle_event(payload())
        self.assertEqual(self.engine.get_status()["capture_input_health"], "live")
        self.clock = 125.0
        self.ready()
        self.assertEqual(self.recorder.ready_received_at, 125.0)
        self.assertIsNone(self.recorder.last_payload_received_at)
        self.assertEqual(self.engine.get_status()["capture_input_health"], "awaiting_frames")
        self.recorder._send_command.assert_not_called()
        # Explicit screenshot callers retain the on-demand command.
        self.recorder.request_full_frame()
        self.recorder._send_command.assert_called_once_with({"cmd": "frame_now"})

    def test_ready_without_frames_reports_stall_after_ten_seconds_and_recovers(self):
        self.ready()
        self.clock = 109.99
        self.assertEqual(self.engine.get_status()["capture_input_health"], "awaiting_frames")
        self.clock = 110.0
        stalled = self.engine.get_status()
        self.assertEqual(stalled["capture_input_health"], "stalled")
        self.assertIsNone(stalled["capture_frame_age"])
        self.assertIn("no capture frames", stalled["capture_error"])
        self.assertIsNone(self.engine._capture_health_error)
        self.clock = 111.0
        self.recorder._handle_event(payload(captured_at=5.0))
        recovered = self.engine.get_status()
        self.assertEqual(recovered["capture_input_health"], "live")
        self.assertEqual(recovered["capture_frame_age"], 0.0)
        self.assertIsNone(recovered["capture_error"])

    def test_frame_and_regions_receipt_clocks_are_independent_of_native_capture_times(self):
        self.ready()
        self.clock = 120.0
        self.recorder._handle_event(payload(captured_at=2.0))
        self.assertEqual(self.recorder.frame_captured_at, 2.0)
        self.assertEqual(self.recorder.last_payload_received_at, 120.0)
        self.clock = 123.0
        self.recorder._handle_event(payload("regions", captured_at=9000.0))
        self.assertEqual(self.recorder.regions_captured_at, 9000.0)
        self.assertEqual(self.recorder.last_payload_received_at, 123.0)
        self.clock = 124.5
        status = self.engine.get_status()
        self.assertEqual(status["capture_input_health"], "live")
        self.assertEqual(status["capture_frame_age"], 1.5)

    def test_empty_or_malformed_payloads_do_not_refresh_receipt_or_replace_accepted_data(self):
        self.ready()
        self.recorder._handle_event(payload())
        accepted = self.recorder.get_latest_frame()
        invalid = [
            {"event": "frame", "jpeg_base64": ""},
            {"event": "frame", "jpeg_base64": "!!!"},
            {"event": "regions"},
            {"event": "regions", "lobby": "!!!"},
            payload(captured_at=float("nan")),
            payload("regions", captured_at="invalid clock"),
        ]
        self.clock = 115.0
        for event in invalid:
            with self.subTest(event=event):
                self.recorder._handle_event(event)
                self.assertEqual(self.recorder.last_payload_received_at, 100.0)
                self.assertEqual(self.recorder.get_latest_frame(), accepted)
        self.assertEqual(self.engine.get_status()["capture_input_health"], "unchanged")

    def test_older_payload_is_unchanged_and_fresh_regions_preserve_explicit_faults(self):
        self.ready()
        self.recorder._handle_event(payload())
        self.clock = 110.0
        unchanged = self.engine.get_status()
        self.assertEqual(unchanged["capture_input_health"], "unchanged")
        self.assertEqual(unchanged["capture_frame_age"], 10.0)
        self.assertIsNone(unchanged["capture_error"])
        self.recorder._handle_event(payload("regions"))
        self.assertEqual(self.engine.get_status()["capture_input_health"], "live")
        self.assertIsNone(self.engine.get_status()["capture_error"])
        self.engine._capture_health_error = "Encoder finalization failed"
        self.recorder._handle_event(payload("regions"))
        self.assertEqual(self.engine.get_status()["capture_error"], "Encoder finalization failed")

    def test_static_window_with_one_payload_and_thirty_seconds_without_events_is_not_a_fault(self):
        self.ready()
        self.recorder._handle_event(payload(captured_at=7.0))
        accepted = self.recorder.get_latest_frame()
        self.clock = 130.0

        unchanged = self.engine.get_status()

        self.assertEqual(unchanged["capture_input_health"], "unchanged")
        self.assertEqual(unchanged["capture_frame_age"], 30.0)
        self.assertIsNone(unchanged["capture_error"])
        self.assertEqual(self.recorder.get_latest_frame(), accepted)
        self.recorder._send_command.assert_not_called()

    def test_status_reads_never_scan_processes_restart_or_request_more_frames(self):
        self.ready()
        self.clock = 150.0
        with patch.object(self.engine, "_refresh_game_process_state") as scan, \
             patch.object(self.recorder, "start") as start, \
             patch.object(self.recorder, "stop") as stop:
            for _ in range(3):
                self.assertEqual(self.engine.get_status()["capture_input_health"], "stalled")
        scan.assert_not_called()
        start.assert_not_called()
        stop.assert_not_called()
        self.recorder._send_command.assert_not_called()

    def test_watchdog_broadcasts_once_per_input_health_transition(self):
        self.ready()
        observed = []
        self.engine._broadcast_status.side_effect = lambda: observed.append(self.engine.get_status()["capture_input_health"])
        sleeps = 0

        def advance(_seconds):
            nonlocal sleeps
            sleeps += 1
            self.clock = {1: 105.0, 2: 111.0, 3: 115.0, 4: 116.0, 5: 130.0, 6: 135.0}.get(sleeps, 135.0)
            if sleeps == 4:
                self.recorder._handle_event(payload("regions"))
            elif sleeps == 7:
                self.engine._running = False

        with patch.object(RustRecorder, "available", new_callable=PropertyMock, return_value=False), \
             patch("app.capture.time.sleep", side_effect=advance), \
             patch.object(self.engine, "_refresh_game_process_state") as scan, \
             patch.object(self.recorder, "start") as start:
            self.engine._recorder_watchdog_loop()
        self.assertEqual(observed, ["awaiting_frames", "stalled", "live", "unchanged"])
        self.assertEqual(sleeps, 7)
        scan.assert_not_called()
        start.assert_not_called()

    def test_start_resets_prior_receipt_clocks_without_requesting_a_frame_before_ready(self):
        self.ready()
        self.recorder._handle_event(payload())
        self.recorder._running = False
        self.recorder._proc = None
        self.recorder._send_command.reset_mock()
        with patch("app.rust_recorder._find_recorder_exe", return_value="synthetic-recorder.exe"), \
             patch("app.rust_recorder.subprocess.Popen", return_value=self.process), \
             patch("app.rust_recorder.threading.Thread"), \
             patch("app.api.settings_api.get_config_value", return_value=None):
            self.assertTrue(self.recorder.start())
        self.assertIsNone(self.recorder.ready_received_at)
        self.assertIsNone(self.recorder.last_payload_received_at)
        self.assertEqual(self.engine.get_status()["capture_input_health"], "waiting_for_game")
        self.recorder._send_command.assert_not_called()
        self.ready()
        self.recorder._send_command.assert_not_called()

    def test_stop_clears_receipts_and_reports_stopped_even_after_live_frames(self):
        self.ready()
        self.recorder._handle_event(payload())
        self.assertEqual(self.engine.get_status()["capture_input_health"], "live")

        status = self.engine.stop()

        self.assertEqual(status["capture_input_health"], "stopped")
        self.assertIsNone(status["capture_frame_age"])
        self.assertIsNone(self.recorder.ready_received_at)
        self.assertIsNone(self.recorder.last_payload_received_at)


if __name__ == "__main__":
    unittest.main()
