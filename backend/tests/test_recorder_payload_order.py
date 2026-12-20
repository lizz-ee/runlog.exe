"""Priority snapshots cannot be overwritten by older queued IPC payloads."""

import base64
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.rust_recorder import RustRecorder


def frame(timestamp, data=b"frame", *, requested=False):
    return {"event": "frame", "jpeg_base64": base64.b64encode(data).decode("ascii"),
            "captured_at": timestamp, "width": 1920, "height": 1080,
            "full_resolution": True, "requested": requested}


def regions(timestamp, data=b"region"):
    return {"event": "regions", "lobby": base64.b64encode(data).decode("ascii"),
            "captured_at": timestamp, "width": 1920, "height": 1080}


class RecorderPayloadOrderTests(unittest.TestCase):
    def setUp(self):
        self.recorder = RustRecorder()
        self.clock = 1000.0
        clock_patch = patch("app.rust_recorder.time.monotonic", side_effect=lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def test_older_frame_cannot_replace_preview_or_acknowledge_requested_native_frame(self):
        self.recorder._handle_event(frame(20.0, b"new snapshot"))
        accepted = self.recorder.get_latest_frame()
        self.recorder._frame_event.clear()
        self.clock = 1001.0

        self.recorder._handle_event(frame(19.0, b"old queued request", requested=True))

        self.assertEqual(self.recorder.get_latest_frame(), accepted)
        self.assertEqual(self.recorder.frame_captured_at, 20.0)
        self.assertEqual(self.recorder.last_payload_received_at, 1000.0)
        self.assertEqual(self.recorder.get_latest_native_frame(), (None, 0))
        self.assertFalse(self.recorder._frame_event.is_set())

    def test_regions_are_ordered_independently_from_the_preview_stream(self):
        self.recorder._handle_event(regions(20.0, b"new region"))
        accepted = self.recorder.get_latest_regions()
        self.recorder._regions_event.clear()
        self.clock = 1001.0
        self.recorder._handle_event(regions(19.0, b"old region"))
        self.assertEqual(self.recorder.get_latest_regions(), accepted)
        self.assertEqual(self.recorder.regions_captured_at, 20.0)
        self.assertEqual(self.recorder.last_payload_received_at, 1000.0)
        self.assertFalse(self.recorder._regions_event.is_set())

        self.recorder._handle_event(frame(19.0, b"independent preview"))
        self.assertEqual(self.recorder.get_latest_frame(), (b"independent preview", 1))
        self.assertEqual(self.recorder.last_payload_received_at, 1001.0)

    def test_geometry_floor_rejects_queued_payloads_before_seed_and_allows_equal_requested_frame(self):
        self.recorder._handle_event(frame(10.0, b"old geometry preview"))
        self.recorder._frame_event.clear()
        self.clock = 1001.0
        self.recorder._handle_event({"event": "geometry_changed", "width": 2560, "height": 1440,
                                     "captured_at": 30.0})
        self.recorder._handle_event(frame(29.0, b"old geometry native request", requested=True))
        self.recorder._handle_event(regions(29.0, b"old geometry regions"))
        self.assertEqual(self.recorder.get_latest_frame(), (b"old geometry preview", 1))
        self.assertEqual(self.recorder.get_latest_regions(), (None, 0))
        self.assertEqual(self.recorder.get_latest_native_frame(), (None, 0))
        self.assertEqual(self.recorder.last_payload_received_at, 1000.0)
        self.assertFalse(self.recorder._frame_event.is_set())
        self.assertFalse(self.recorder._regions_event.is_set())

        self.recorder._handle_event(frame(30.0, b"priority seed"))
        self.recorder._handle_event(regions(30.0, b"priority seed regions"))
        self.assertEqual(self.recorder.get_latest_native_frame(), (None, 0))
        self.clock = 1002.0
        self.recorder._handle_event(frame(30.0, b"same pixels explicitly requested", requested=True))
        self.assertEqual(self.recorder.get_latest_native_frame(), (b"same pixels explicitly requested", 1))
        self.assertEqual(self.recorder.get_latest_frame()[1], 3)
        self.assertEqual(self.recorder.last_payload_received_at, 1002.0)

    def test_device_only_geometry_change_advances_floor_without_dimension_change(self):
        self.recorder._handle_event({"event": "geometry_changed", "width": 1920, "height": 1080,
                                     "captured_at": 10.0})
        self.recorder._handle_event(frame(10.0, b"previous device"))
        self.recorder._direct_output_idx = 3
        self.recorder._handle_event({"event": "geometry_changed", "width": 1920, "height": 1080,
                                     "device_changed": True, "captured_at": 20.0})
        self.clock = 1001.0
        self.recorder._handle_event(frame(15.0, b"queued from previous device"))
        self.assertEqual(self.recorder.get_latest_frame(), (b"previous device", 1))
        self.assertIsNone(self.recorder._direct_output_idx)
        self.recorder._handle_event(regions(20.0, b"new device"))
        self.assertEqual(self.recorder.get_latest_regions(), ({"lobby": b"new device"}, 1))
        self.recorder._handle_event({"event": "geometry_changed", "width": 640, "height": 480,
                                     "captured_at": 19.0})
        self.assertEqual((self.recorder.width, self.recorder.height), (1920, 1080))
        self.assertEqual(self.recorder.geometry["captured_at"], 20.0)

    def test_legacy_missing_timestamps_use_receipt_time_and_still_obey_floor(self):
        legacy = frame(None, b"legacy preview")
        legacy.pop("captured_at")
        self.recorder._handle_event(legacy)
        self.assertEqual(self.recorder.frame_captured_at, 1000.0)
        self.clock = 1001.0
        self.recorder._handle_event(regions(None, b"legacy region"))
        self.assertEqual(self.recorder.regions_captured_at, 1001.0)
        self.clock = 1002.0
        self.recorder._handle_event({"event": "geometry_changed", "width": 1920, "height": 1080})
        self.recorder._handle_event(frame(1001.0, b"older than geometry"))
        self.assertEqual(self.recorder.get_latest_frame(), (b"legacy preview", 1))
        self.recorder._handle_event(frame(1002.0, b"current preview"))
        self.assertEqual(self.recorder.get_latest_frame(), (b"current preview", 2))

    def test_start_and_stop_reset_ordering_so_new_process_epoch_is_accepted(self):
        self.recorder._handle_event({"event": "geometry_changed", "width": 1920, "height": 1080,
                                     "captured_at": 2000.0})
        self.recorder._handle_event(frame(2000.0))
        self.recorder._handle_event(regions(2000.0))
        process = SimpleNamespace(pid=7, poll=Mock(return_value=None), wait=Mock())
        with patch("app.rust_recorder._find_recorder_exe", return_value="synthetic-recorder.exe"), \
             patch("app.rust_recorder.subprocess.Popen", return_value=process), \
             patch("app.rust_recorder.threading.Thread"), \
             patch("app.api.settings_api.get_config_value", return_value=None):
            self.assertTrue(self.recorder.start())
        self.recorder._handle_event(frame(1.0, b"new epoch"))
        self.recorder._handle_event(regions(1.0, b"new epoch region"))
        self.assertEqual(self.recorder.get_latest_frame()[0], b"new epoch")
        self.assertEqual(self.recorder.get_latest_regions()[0], {"lobby": b"new epoch region"})
        self.assertEqual(self.recorder.frame_captured_at, 1.0)
        self.recorder._send_command = Mock(return_value=True)
        self.recorder.stop()
        self.assertIsNone(self.recorder._last_frame_captured_at)
        self.assertIsNone(self.recorder._last_regions_captured_at)
        self.assertIsNone(self.recorder._geometry_captured_at_floor)
        self.assertEqual(self.recorder.frame_captured_at, 0.0)
        self.assertEqual(self.recorder.regions_captured_at, 0.0)


if __name__ == "__main__":
    unittest.main()
