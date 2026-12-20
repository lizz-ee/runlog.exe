"""Native IPC and audio ownership checks use synthetic data and owned handles."""

import base64
import ctypes
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch, call
import wave

import numpy as np

from app.audio_sidecar import AudioSidecarRecorder
from app.rust_recorder import RustRecorder
from app import perf, wasapi_loopback


class RecorderRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.recorder = RustRecorder()

    def start(self, path="part1.mp4", started_at=100.0):
        self.recorder._handle_event({"event": "recording_started", "path": path,
                                     "started_at": started_at, "width": 1920, "height": 1080,
                                     "output_width": 1280, "output_height": 720})

    def test_geometry_change_retains_original_segment_metadata_until_ack(self):
        self.start()
        self.recorder._handle_event({"event": "geometry_changed", "width": 2560, "height": 1440,
                                     "previous_width": 1920, "previous_height": 1080, "captured_at": 102})
        self.recorder._handle_event({"event": "recording_interrupted", "path": "part1.mp4",
                                     "reason": "Capture geometry changed", "recoverable": True})
        self.assertEqual(self.recorder.recording_state, "interrupted")
        self.assertEqual((self.recorder.width, self.recorder.height), (2560, 1440))
        self.assertEqual(self.recorder.recording_geometry["output_width"], 1280)
        self.recorder._handle_event({"event": "recording_stopped", "path": "part1.mp4", "duration": 2,
                                     "frames": 60, "finalized": True, "started_at": 100,
                                     "width": 1920, "height": 1080, "output_width": 1280, "output_height": 720,
                                     "interrupted_reason": "Capture geometry changed", "recoverable": True})
        result = self.recorder.recording_last_stop
        self.assertTrue(result["finalized"])
        self.assertTrue(result["recoverable"])
        self.assertEqual(result["started_at"], 100)
        self.assertEqual(result["geometry"]["width"], 1920)
        self.assertEqual(self.recorder.recording_state, "idle")

    def test_delayed_old_segment_ack_cannot_stop_new_segment(self):
        self.start("part2.mp4", 102.5)
        self.recorder._handle_event({"event": "recording_stopped", "path": "part1.mp4", "duration": 2,
                                     "frames": 60, "finalized": True})
        self.assertTrue(self.recorder.recording)
        self.assertEqual(self.recorder.recording_path, "part2.mp4")
        self.assertEqual(self.recorder.recording_started_at, 102.5)

    def test_native_and_region_frames_retain_acquisition_clock_and_dimensions(self):
        payload = base64.b64encode(b"synthetic JPEG bytes").decode("ascii")
        self.recorder._handle_event({"event": "frame", "jpeg_base64": payload, "full_resolution": True,
                                     "captured_at": 123.25, "width": 3840, "height": 2160})
        self.recorder._handle_event({"event": "regions", "lobby": payload,
                                     "captured_at": 122.75, "width": 3840, "height": 2160})
        self.assertEqual(self.recorder.native_frame_captured_at, 123.25)
        self.assertEqual(self.recorder.frame_geometry, {"width": 3840, "height": 2160})
        self.assertEqual(self.recorder.regions_captured_at, 122.75)
        self.assertEqual(self.recorder.regions_geometry["height"], 2160)

    def test_window_capture_preserves_requested_fps_without_desktop_encoder_probe(self):
        self.recorder._running = True
        self.recorder._proc = Mock()
        self.recorder._proc.poll.return_value = None

        def acknowledge(command):
            self.recorder._handle_event({"event": "recording_started", "path": command["path"]})
            return True

        with patch.dict(os.environ, {"RUNLOG_ALLOW_DESKTOP_CAPTURE": "0"}), \
             patch("app.api.settings_api.get_config_value", return_value=True), \
             patch.object(self.recorder, "_can_use_direct_nvenc") as probe, \
             patch.object(self.recorder, "_send_command", side_effect=acknowledge) as send:
            self.assertTrue(self.recorder.start_recording("window.mp4", fps=60))
        probe.assert_not_called()
        self.assertEqual(send.call_args.args[0]["fps"], 60)

    def test_periodic_native_sized_preview_cannot_acknowledge_one_shot(self):
        payload = base64.b64encode(b"periodic native-sized JPEG").decode("ascii")
        self.recorder._handle_event({"event": "frame", "jpeg_base64": payload,
                                     "full_resolution": True, "requested": False})
        self.assertEqual(self.recorder.get_latest_native_frame(), (None, 0))
        self.recorder._handle_event({"event": "frame", "jpeg_base64": payload,
                                     "full_resolution": True, "requested": True})
        self.assertEqual(self.recorder.get_latest_native_frame(), (b"periodic native-sized JPEG", 1))


class AudioOwnershipTests(unittest.TestCase):
    def test_timed_out_writer_remains_owned_until_closed_and_timing_is_published(self):
        with tempfile.TemporaryDirectory() as directory:
            target = str(Path(directory) / "game_audio.wav")
            recorder = AudioSidecarRecorder()
            ready, release = threading.Event(), threading.Event()

            def synthetic_capture(path):
                recorder.status.capture_scope = "process"
                with wave.open(path, "wb") as output:
                    output.setnchannels(2)
                    output.setsampwidth(2)
                    output.setframerate(48000)
                    output.writeframes(b"\0" * 480 * 4)
                    recorder._observe_packet(480, 100.025)
                    ready.set()
                    release.wait(2)
                return True

            with patch.object(recorder, "_try_process_loopback", side_effect=synthetic_capture):
                try:
                    self.assertTrue(recorder.start(target, video_started_at=100))
                    self.assertTrue(ready.wait(1))
                    stop_event = recorder._stop
                    self.assertIsNone(recorder.stop(timeout=0.01))
                    self.assertTrue(Path(target + ".recording").exists())
                    self.assertFalse(recorder.start(str(Path(directory) / "second.wav")))
                    self.assertIs(recorder._stop, stop_event)
                    self.assertTrue(stop_event.is_set())
                finally:
                    release.set()
                    recorder.stop(timeout=2)
            timing = json.loads(Path(target + ".timing.json").read_text())
            self.assertFalse(Path(target + ".recording").exists())
            self.assertEqual(timing["capture_scope"], "process")
            self.assertEqual(timing["timestamp_source"], "wasapi_qpc")
            self.assertEqual(timing["frames_written"], 480)
            self.assertAlmostEqual(timing["first_sample_at"] - timing["video_started_at"], 0.025)
            self.assertTrue(timing["complete"])

    def test_game_only_failure_does_not_implicitly_record_system_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = AudioSidecarRecorder()
            with patch.object(recorder, "_try_process_loopback", return_value=False), \
                 patch.object(recorder, "_record_loop_system") as system:
                recorder.start(str(Path(directory) / "audio.wav"))
                recorder._thread.join(timeout=1)
                system.assert_not_called()
                self.assertFalse(recorder.active)
                self.assertEqual(recorder.status.capture_scope, "off")

    def test_first_reliable_packet_backdates_previous_pcm_samples(self):
        recorder = AudioSidecarRecorder()
        recorder._observe_packet(480, None, 4)
        recorder._observe_packet(480, 500.1)
        self.assertAlmostEqual(recorder.status.first_sample_at, 500.09)
        self.assertEqual(recorder.status.timestamp_errors, 1)

    def test_nonfinite_float_audio_is_converted_to_valid_pcm(self):
        values = np.array([np.nan, np.inf, -np.inf, 0], dtype=np.float32)
        pcm = np.frombuffer(AudioSidecarRecorder._float_to_pcm16(values), dtype="<i2")
        self.assertEqual(pcm.tolist(), [0, 32767, -32767, 0])

    def test_silence_padding_preserves_packet_gap_duration(self):
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wasapi_loopback._write_silence(wav, 100000, 4)
        with wave.open(io.BytesIO(output.getvalue()), "rb") as wav:
            self.assertEqual(wav.getnframes(), 100000)


@unittest.skipUnless(os.name == "nt", "Windows COM ABI checks")
class ActivationOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.kernel32, _, _ = wasapi_loopback._configure_activation_apis()

    def test_pending_com_reference_retains_handler_after_caller_cancels(self):
        event = self.kernel32.CreateEventW(None, True, False, None)
        pointer, state = wasapi_loopback._build_completion_handler(event)
        wasapi_loopback._handler_addref(pointer.value)
        wasapi_loopback._handler_release(pointer.value)
        self.assertIn(pointer.value, wasapi_loopback._handler_states)
        wasapi_loopback._handler_activated(pointer.value, None)
        self.assertTrue(state["completed"].is_set())
        self.assertEqual(wasapi_loopback._handler_release(pointer.value), 0)
        self.assertNotIn(pointer.value, wasapi_loopback._handler_states)

    def test_query_interface_compares_entire_guid(self):
        event = self.kernel32.CreateEventW(None, True, False, None)
        pointer, _ = wasapi_loopback._build_completion_handler(event)
        try:
            iid = wasapi_loopback._guid(wasapi_loopback._IID_ICompletionHandler)
            iid.Data2 ^= 1
            output = ctypes.c_void_p()
            result = wasapi_loopback._handler_query(pointer.value, ctypes.byref(iid), ctypes.byref(output))
            self.assertNotEqual(result, 0)
            self.assertFalse(output.value)
        finally:
            wasapi_loopback._handler_release(pointer.value)


class BackgroundProcessTests(unittest.TestCase):
    def test_live_encoder_pid_is_excluded_from_processing_qos(self):
        with patch.object(perf, "_IS_WIN", True), patch.object(perf, "_iter_child_pids", return_value=iter([11, 22, 33])), \
             patch.object(perf, "set_pid_background", return_value=True) as change:
            self.assertEqual(perf.background_inflight_decoders(1, exclude_pids=(22,)), 2)
        self.assertEqual(change.call_args_list, [call(11), call(33)])


if __name__ == "__main__":
    unittest.main()
