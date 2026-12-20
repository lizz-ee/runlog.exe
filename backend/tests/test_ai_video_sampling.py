"""Bounded video sampling and mocked API uploads without game capture or billing."""

import base64
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from app import ai_client
from app.alpha.contracts import NarrativeResponse
from app.processing_control import processing_work


class SamplePlanningTests(unittest.TestCase):
    def test_timeline_end_and_late_events_survive_bounded_sampling(self):
        events = [{"t": index} for index in range(100)]
        for budget in range(1, 15):
            points = ai_client._video_sample_times(100, budget, events)
            self.assertLessEqual(len(points), budget)
            self.assertAlmostEqual(points[-1], 99.75)
            if budget > 1:
                self.assertEqual(points[0], 0)
        order = ai_client._coverage_order(ai_client._video_sample_times(100, 8, events))
        self.assertEqual(order[:2], [0, 99.75])

    def test_hint_sidecar_is_bounded_and_retains_late_events(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "video.mp4"
            sidecar = Path(str(source) + ".events")
            sidecar.write_bytes(b'{"t":1}\n' + b'x' * (1024 * 1024 + 100) + b'\n{"t":98}\n')
            events = ai_client._load_video_event_hints(str(source))
            self.assertEqual([event["t"] for event in events], [1, 98])

    def test_sampler_caps_frame_pixels_base64_bytes_and_uses_single_frame_seeks(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "video.mp4"
            source.write_bytes(b"source-video-placeholder")
            commands = []

            def run(command, **kwargs):
                commands.append(command)
                if command[0] == "ffprobe":
                    return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"format": {"duration": "12"},
                        "streams": [{"width": 1920, "height": 1080, "avg_frame_rate": "30/1"}]}))
                width, height = (int(value) for value in re.search(r"scale=(\d+):(\d+)", command[command.index("-vf") + 1]).groups())
                Image.new("RGB", (width, height), (40, 100, 130)).save(command[-1], quality=95)
                return SimpleNamespace(returncode=0, stderr=b"")

            with patch("app.ai_client.subprocess.run", side_effect=run):
                frames = ai_client.sample_video_frames(str(source), str(Path(directory) / "frames"),
                    max_frames=6, max_edge=800, max_pixels=400_000, max_bytes=60_000)
            self.assertEqual(len(frames), 6)
            self.assertEqual(frames[0]["timestamp_seconds"], 0)
            self.assertGreater(frames[-1]["timestamp_seconds"], 11)
            encoded_bytes = 0
            for frame in frames:
                path = Path(frame["path"])
                encoded_bytes += len(base64.b64encode(path.read_bytes()))
                with Image.open(path) as image:
                    self.assertLessEqual(max(image.size), 800)
                    self.assertLessEqual(image.width * image.height, 400_000)
            self.assertLessEqual(encoded_bytes, 60_000)
            for command in commands[1:]:
                self.assertEqual(command[command.index("-frames:v") + 1], "1")
                self.assertLess(command.index("-ss"), command.index("-i"))

    def test_sampling_budget_excludes_scheduler_wait_but_charges_active_work(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "video.mp4"
            source.touch()
            wall = 100.0
            samples = []

            def schedule():
                nonlocal wall
                wall += 60.0

            def media(command, **kwargs):
                nonlocal wall
                if command[0] == "ffprobe":
                    return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
                        "format": {"duration": "12"}, "streams": [{"width": 64, "height": 40}],
                    }))
                samples.append(command)
                wall += 0.6
                Image.new("RGB", (64, 40), "blue").save(command[-1])
                return subprocess.CompletedProcess(command, 0, stderr=b"")

            with patch("app.processing_control.monotonic", side_effect=lambda: wall), \
                 processing_work(schedule, lambda: False), patch.object(ai_client, "run_media", side_effect=media):
                frames = ai_client.sample_video_frames(str(source), directory, max_frames=8, timeout=1.0)
            self.assertEqual(len(samples), 2)
            self.assertEqual(len(frames), 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Synthetic video needs FFmpeg")
    def test_actual_synthetic_low_fps_video_includes_last_samples(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "short.mp4"
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=blue:s=640x360:r=2", "-t", "3", "-c:v", "mpeg4", "-an", str(source)],
                           check=True, capture_output=True, timeout=20)
            frames = ai_client.sample_video_frames(str(source), str(Path(directory) / "frames"), max_frames=4)
            self.assertEqual(len(frames), 4)
            self.assertGreater(frames[-1]["timestamp_seconds"], 2)
            self.assertTrue(all(Path(frame["path"]).is_file() for frame in frames))


class VideoAPIUploadTests(unittest.TestCase):
    def test_image_preparation_dispatch_and_response_each_observe_the_gate(self):
        trace = []
        def encode(path, **kwargs):
            trace.append(path)
            return "image/jpeg", "AAAA"

        def post(**kwargs):
            trace.append("HTTP")
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="OK")])

        with processing_work(lambda: trace.append("check")), \
             patch.object(ai_client.settings, "anthropic_api_key", "test-key"), \
             patch.object(ai_client, "_encode_image_for_api", side_effect=encode), \
             patch("anthropic.Anthropic") as client:
            client.return_value.messages.create.side_effect = post
            result = ai_client.run_api_prompt("phase two", model=ai_client.MODEL_SONNET_API, images=["one", "two"])
        self.assertEqual(result, "OK")
        self.assertEqual(trace, ["check", "one", "check", "two", "check", "HTTP", "check"])

    def test_video_path_becomes_timestamped_images_and_temporary_files_are_removed(self):
        captured_paths = []

        def sample(video_path, output_dir, **kwargs):
            frames = []
            for index, timestamp in enumerate((0, 29.75)):
                path = Path(output_dir) / f"sample_{index}.jpg"
                Image.new("RGB", (32, 32), "blue").save(path)
                captured_paths.append(path)
                frames.append({"path": str(path), "timestamp_seconds": timestamp})
            return frames

        response = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(
            type="text", text='{"grade":null,"summary":"Observed samples","highlights":[]}')])
        with patch.object(ai_client.settings, "anthropic_api_key", "test-key"), \
                patch("app.ai_client.sample_video_frames", side_effect=sample) as sampler, \
                patch("anthropic.Anthropic") as client:
            client.return_value.messages.create.return_value = response
            text = ai_client.run_api_prompt("Describe observations", video_path="unread-source.mp4",
                                            model=ai_client.MODEL_SONNET_API, response_schema=NarrativeResponse)
            self.assertEqual(json.loads(text)["summary"], "Observed samples")
            content = client.return_value.messages.create.call_args.kwargs["messages"][0]["content"]
        self.assertEqual(sum(block["type"] == "image" for block in content), 2)
        self.assertFalse(any(block["type"] == "video" for block in content))
        self.assertTrue(any("29.750" in block.get("text", "") for block in content))
        self.assertTrue(all(not path.exists() for path in captured_paths))
        sampler.assert_called_once()


if __name__ == "__main__":
    unittest.main()
