"""Bounded crash recovery exercises only owned temporary PCM files and handles."""

import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from app import recording_media
from app.audio_sidecar import AudioSidecarRecorder


class AudioClockCheckpointTests(unittest.TestCase):
    def test_first_reliable_packet_checkpoints_once_outside_the_writer_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = AudioSidecarRecorder()
            recorder.status.path = str(Path(directory) / "audio.wav")
            recorder.status.active = True
            recorder.status.video_started_at = 100.0
            recorder.status.capture_scope = "process"
            write = recorder._write_timing

            def checkpoint(path):
                self.assertTrue(recorder._lock.acquire(blocking=False))
                recorder._lock.release()
                write(path)

            with patch.object(recorder, "_write_timing", side_effect=checkpoint) as published:
                recorder._observe_packet(480, None, 4)
                published.assert_not_called()
                recorder._observe_packet(480, 100.035)
                recorder._observe_packet(480, 100.045)
                published.assert_called_once()
            timing = json.loads(Path(recorder.status.path + ".timing.json").read_text())
            self.assertAlmostEqual(timing["first_sample_at"], 100.025)
            self.assertEqual(timing["video_started_at"], 100.0)
            self.assertEqual(timing["frames_written"], 960)
            self.assertTrue(timing["active"])
            self.assertFalse(timing["complete"])

    def test_new_writer_uses_process_creation_identity_and_cannot_replace_an_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = str(Path(directory) / "audio.wav")
            recorder = AudioSidecarRecorder()
            thread = Mock()
            thread.is_alive.return_value = False
            with patch("app.audio_sidecar.threading.Thread", return_value=thread):
                self.assertTrue(recorder.start(audio, video_started_at=100))
            marker = Path(audio + ".recording")
            ownership = json.loads(marker.read_text())
            self.assertEqual(ownership["owner_pid"], os.getpid())
            self.assertTrue(ownership["writer_token"])
            if os.name == "nt":
                self.assertTrue(ownership["owner_created_at"].startswith("windows:"))
            other = AudioSidecarRecorder()
            self.assertFalse(other.start(audio, video_started_at=200))
            self.assertEqual(json.loads(marker.read_text()), ownership)
            recorder._release_marker(audio, ownership["writer_token"])


@unittest.skipUnless(os.name == "nt", "Recovery requires exclusive Windows handles")
class OrphanAudioRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.canonical = Path(self.directory.name) / "run_fixture.mp4"
        self.audio = Path(recording_media.sidecar_audio_path(str(self.canonical)))
        self.marker = Path(str(self.audio) + ".recording")
        self.ownership = {"schema_version": 1, "owner_pid": 987654,
                          "owner_created_at": "windows:original", "writer_token": "test-writer",
                          "video_started_at": 100.0, "sample_rate": 48000,
                          "channels": 2, "capture_scope": "process"}
        self.marker.write_text(json.dumps(self.ownership))

    def tearDown(self):
        self.directory.cleanup()

    def pcm(self, frames=480):
        data = struct.pack("<hh", 123, -123) * frames
        header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36, b"WAVE", b"fmt ", 16,
                             1, 2, 48000, 192000, 4, 16, b"data", 0)
        self.audio.write_bytes(header + data)
        return header, data

    def recover(self, state=("dead", None), **kwargs):
        with patch.object(recording_media, "_process_snapshot", return_value=state):
            return recording_media.reconcile_audio_marker(str(self.canonical), **kwargs)

    def test_dead_owner_header_zero_recovers_actual_frames_without_touching_pcm(self):
        header, data = self.pcm(960)
        result = self.recover()
        self.assertEqual(result["status"], "recovered", result)
        self.assertEqual(result["frames_written"], 960)
        self.assertTrue(result["clock_unknown"])
        self.assertFalse(result["usable_for_mux"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.audio.read_bytes()[44:], data)
        with wave.open(str(self.audio), "rb") as recovered:
            self.assertEqual(recovered.getnframes(), 960)
        backup = json.loads(Path(str(self.audio) + ".recovery.json").read_text())
        self.assertEqual(bytes.fromhex(backup["original_header_hex"]), header)
        timing = json.loads(Path(str(self.audio) + ".timing.json").read_text())
        self.assertTrue(timing["recovered"])
        self.assertIsNone(timing["first_sample_at"])

    def test_first_clock_checkpoint_preserves_alignment_after_header_repair(self):
        self.pcm(960)
        Path(str(self.audio) + ".timing.json").write_text(json.dumps({
            "first_sample_at": 100.025, "video_started_at": 100,
            "capture_scope": "process", "timestamp_source": "wasapi_qpc", "frames_written": 480,
        }))
        result = self.recover()
        self.assertTrue(result["usable_for_mux"], result)
        self.assertFalse(result["clock_unknown"])
        timing = json.loads(Path(str(self.audio) + ".timing.json").read_text())
        self.assertEqual(timing["frames_written"], 960)
        self.assertAlmostEqual(timing["first_sample_at"] - timing["video_started_at"], 0.025)

    def test_an_open_wav_handle_prevents_repair_even_when_metadata_claims_dead_owner(self):
        header, _data = self.pcm()
        with self.audio.open("r+b"):
            result = self.recover()
        self.assertEqual(result["status"], "unavailable", result)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.audio.read_bytes()[:44], header)

    def test_live_matching_identity_is_preserved_and_reused_pid_is_recoverable(self):
        self.pcm()
        result = self.recover(("alive", "windows:original"))
        self.assertEqual(result["status"], "active")
        self.assertTrue(self.marker.exists())
        result = self.recover(("alive", "windows:new-process"))
        self.assertEqual(result["status"], "recovered", result)
        timing = json.loads(Path(str(self.audio) + ".timing.json").read_text())
        self.assertEqual(timing["recovery_reason"], "owner_pid_reused")

    def test_current_process_requires_explicit_writer_inventory(self):
        self.pcm()
        self.ownership["owner_pid"] = os.getpid()
        self.marker.write_text(json.dumps(self.ownership))
        self.assertEqual(self.recover(("alive", "windows:original"))["status"], "active")
        self.assertEqual(self.recover(("alive", "windows:original"),
                                     active_audio_paths={str(self.audio)})["status"], "active")
        result = self.recover(("alive", "windows:original"), active_audio_paths=set())
        self.assertEqual(result["status"], "recovered", result)

    def test_unknown_owner_is_untouched(self):
        self.pcm()
        result = self.recover(("unknown", None), active_audio_paths=set())
        self.assertEqual(result["status"], "unknown_owner")
        self.assertTrue(self.marker.exists())

    def test_dead_owner_without_file_or_samples_turns_audio_off(self):
        result = self.recover()
        self.assertEqual(result["status"], "audio_off", result)
        self.assertFalse(self.marker.exists())
        self.marker.write_text(json.dumps(self.ownership))
        self.pcm(0)
        result = self.recover()
        self.assertEqual(result["status"], "audio_off", result)
        self.assertFalse(self.marker.exists())
        timing = json.loads(Path(str(self.audio) + ".timing.json").read_text())
        self.assertEqual(timing["capture_scope"], "off")
        self.assertEqual(timing["frames_written"], 0)

    def test_legacy_marker_needs_explicit_permission_and_exclusive_existing_file(self):
        self.marker.write_text("Audio writer is active")
        self.pcm()
        result = recording_media.reconcile_audio_marker(str(self.canonical), active_audio_paths=set())
        self.assertEqual(result["status"], "unknown_owner")
        result = recording_media.reconcile_audio_marker(str(self.canonical), active_audio_paths=set(),
                                                        allow_legacy_recovery=True)
        self.assertEqual(result["status"], "recovered", result)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
