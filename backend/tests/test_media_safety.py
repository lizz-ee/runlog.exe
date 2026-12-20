"""Exercise recording safety with generated media, without capturing a game or audio."""

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from PIL import Image

from app import game_profiles, video_processor
from app.api import capture_api


class PathAndProfileSafetyTests(unittest.TestCase):
    def test_media_paths_reject_traversal_and_similarly_named_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "media"
            media.mkdir()
            for value in ("../outside.mp4", r"..\outside.mp4", str(root / "media_extra" / "private.mp4")):
                with self.subTest(value=value), self.assertRaises(HTTPException) as error:
                    capture_api._safe_path(str(media), value)
                self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(capture_api._safe_path(str(media), "run/clip.mp4"), str(media / "run" / "clip.mp4"))

    def test_profile_apply_and_rollback_reject_active_capture(self):
        engine = SimpleNamespace(_recording=True, _recording_lock=threading.RLock(), restart_recorder=Mock())
        with patch.object(capture_api, "_engine", engine), \
             patch.object(game_profiles, "install_game_profile") as install, \
             patch.object(game_profiles, "rollback_game_profile") as rollback:
            with self.assertRaises(HTTPException) as error:
                capture_api.update_capture_profile({})
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException) as error:
                capture_api.rollback_capture_profile()
            self.assertEqual(error.exception.status_code, 409)
            install.assert_not_called()
            rollback.assert_not_called()
            engine.restart_recorder.assert_not_called()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")
class SyntheticMediaSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.clips = self.root / "clips"
        self.run_dir = self.clips / "run_20260101_000000"
        self.run_dir.mkdir(parents=True)
        self.video = self.run_dir / "run_20260101_000000.mp4"

    def tearDown(self):
        self.directory.cleanup()

    def make_video(self, audio=False):
        command = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=5",
        ]
        if audio:
            command += ["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=5"]
        command += ["-c:v", "libx264", "-preset", "ultrafast", "-g", "30"]
        if audio:
            command += ["-c:a", "aac"]
        command += [str(self.video)]
        subprocess.run(command, check=True, capture_output=True, timeout=30)

    def make_short_audio(self):
        audio = Path(video_processor._sidecar_audio_path(str(self.video)))
        with wave.open(str(audio), "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(48000)
            output.writeframes(b"\0" * 48000 * 2 * 2)
        return audio

    def probe(self, path):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=15,
        )
        return json.loads(result.stdout)

    def test_short_sidecar_preserves_complete_video_and_adds_audio(self):
        self.make_video()
        audio = self.make_short_audio()
        before = float(self.probe(self.video)["format"]["duration"])
        self.assertTrue(video_processor._mux_sidecar_audio(str(self.video)))
        metadata = self.probe(self.video)
        self.assertAlmostEqual(float(metadata["format"]["duration"]), before, delta=0.1)
        self.assertTrue(any(stream["codec_type"] == "audio" for stream in metadata["streams"]))
        self.assertFalse(audio.exists())

    def test_failed_duration_validation_keeps_original_and_sidecar(self):
        self.make_video()
        audio = self.make_short_audio()
        original = hashlib.sha256(self.video.read_bytes()).hexdigest()
        with patch.object(video_processor, "_get_video_duration", side_effect=[5.0, 1.0]):
            self.assertFalse(video_processor._mux_sidecar_audio(str(self.video)))
        self.assertEqual(hashlib.sha256(self.video.read_bytes()).hexdigest(), original)
        self.assertTrue(audio.exists())
        self.assertFalse(self.video.with_name(self.video.stem + "_muxing.mp4").exists())

    def test_custom_clip_keeps_source_audio_stream(self):
        self.make_video(audio=True)
        request = capture_api.ClipCutRequest(
            source=f"{self.run_dir.name}/{self.video.name}", in_point=1, out_point=3, name="test clip",
        )
        with patch.object(capture_api, "CLIPS_DIR", str(self.clips)):
            response = capture_api.cut_custom_clip(request)
        payload = json.loads(response.body)
        self.assertEqual(payload["status"], "created")
        metadata = self.probe(self.clips / payload["filename"])
        self.assertTrue(any(stream["codec_type"] == "audio" for stream in metadata["streams"]))

    def test_recording_db_failure_never_reports_success(self):
        self.make_video()
        screenshots = self.run_dir / "screenshots"
        screenshots.mkdir()
        Image.new("RGB", (160, 90), "black").save(screenshots / "stats_1.jpg")
        from app.alpha.hybrid_router import HybridRouter
        from app.api import settings_api
        phases = []
        with patch.object(settings_api, "get_config_value", return_value="alpha"), \
             patch.object(HybridRouter, "process_run", return_value={"map_name": "Outpost", "survived": True}), \
             patch.object(video_processor, "save_run_to_db", return_value=None) as save, \
             patch.object(video_processor, "_save_metrics"), \
             patch.object(video_processor, "_analyze_with_screenshots") as cloud:
            result = video_processor.process_recording(
                str(self.video), str(self.clips), on_phase=lambda phase, detail=None: phases.append(phase),
            )
        save.assert_called_once()
        cloud.assert_not_called()
        self.assertNotEqual(result["status"], "success")
        self.assertIsNone(result["run_id"])
        self.assertIn("phase1_failed", phases)


if __name__ == "__main__":
    unittest.main()
