"""Recovered recording timelines use generated media, never live capture or AI."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
import wave

import numpy as np
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import recording_media, video_processor
from app.alpha.audio_analyzer import AudioAnalyzer
from app.capture import AutoCapture
from app.database import Base
from app.models import Run


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is required")
class RecordingTimelineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.video = self.root / "run_20260101_000000.mp4"

    def tearDown(self):
        self.directory.cleanup()

    def video_part(self, path, color="red", size="320x180", duration=1):
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=30:d={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path),
        ], capture_output=True, check=True, timeout=20)

    def manifest(self, *parts):
        metadata = {"schema_version": 1, "segments": [
            {"path": path.name, "offset_seconds": offset, "started_at": 100 + offset,
             "geometry": {"width": width, "height": height}}
            for path, offset, width, height in parts
        ]}
        Path(str(self.video) + ".segments.json").write_text(json.dumps(metadata), encoding="utf-8")
        return metadata

    def pixel(self, path, timestamp):
        result = subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(timestamp),
            "-i", str(path), "-frames:v", "1", "-vf", "crop=2:2:160:90",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ], capture_output=True, check=True, timeout=15)
        return np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 3).mean(axis=0)

    def make_audio(self, offset=0.0, tone_start=0.0, tone_end=0.8):
        sample_rate = 48000
        times = np.arange(int(1.2 * sample_rate)) / sample_rate
        samples = np.sin(2 * np.pi * 700 * times) * 0.6
        samples[(times < tone_start) | (times >= tone_end)] = 0
        path = Path(video_processor._sidecar_audio_path(str(self.video)))
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            output.writeframes((samples * 32767).astype("<i2").tobytes())
        Path(str(path) + ".timing.json").write_text(json.dumps({
            "first_sample_at": 100 + offset, "video_started_at": 100,
            "capture_scope": "process", "sample_rate": sample_rate,
            "frames_written": len(samples), "timestamp_errors": 0, "complete": True,
        }), encoding="utf-8")
        return path

    def decoded_audio(self, path):
        result = subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
            "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
        ], capture_output=True, check=True, timeout=15)
        return np.frombuffer(result.stdout, dtype="<f4")

    def rms(self, audio, start, end):
        return np.sqrt(np.mean(np.square(audio[int(start * 16000):int(end * 16000)])))

    def test_variable_geometry_gaps_and_overlaps_keep_capture_timestamps_and_sources(self):
        second = self.root / "run_20260101_000000_part_002.mp4"
        third = self.root / "run_20260101_000000_part_003.mp4"
        self.video_part(self.video)
        self.video_part(second, "green", "200x200")
        self.video_part(third, "blue", "640x360")
        sources = [self.video, second, third]
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
        original_metadata = self.manifest((self.video, 0, 320, 180), (second, 1.4, 200, 200), (third, 2.0, 640, 360))
        review = Path(recording_media.normalize_recording_segments(str(self.video)))
        info = recording_media._probe(review)
        self.assertNotEqual(review, self.video)
        self.assertEqual((info["width"], info["height"]), (320, 180))
        self.assertAlmostEqual(info["duration"], 3.0, delta=0.04)
        self.assertGreater(self.pixel(review, 0.5)[0], 200)
        self.assertLess(self.pixel(review, 1.2).max(), 8)
        self.assertGreater(self.pixel(review, 1.7)[1], 100)
        self.assertGreater(self.pixel(review, 2.7)[2], 200)
        self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})
        final_metadata = json.loads(Path(str(self.video) + ".segments.json").read_text())
        self.assertEqual(final_metadata["segments"], original_metadata["segments"])
        self.assertEqual(final_metadata["joined_path"], review.name)
        with patch.object(recording_media, "_run_ffmpeg") as encode:
            self.assertEqual(recording_media.normalize_recording_segments(str(self.video)), str(review))
        encode.assert_not_called()

    def test_simultaneous_normalization_reuses_one_verified_output_and_one_decoder(self):
        second = self.root / "part_002.mp4"
        self.video_part(self.video, duration=0.5)
        self.video_part(second, "blue", "200x200", duration=0.5)
        self.manifest((self.video, 0, 320, 180), (second, 0.7, 200, 200))
        encode = recording_media._run_ffmpeg
        commands = []

        def observed(command, timeout):
            commands.append(command)
            self.assertEqual(command.count("-i"), 1)
            return encode(command, timeout)

        with patch.object(recording_media, "_run_ffmpeg", side_effect=observed):
            with ThreadPoolExecutor(max_workers=2) as executor:
                outputs = list(executor.map(recording_media.normalize_recording_segments, [str(self.video)] * 2))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(len(commands), 3)  # Two sequential encodes and one stream-copy concat.
        self.assertEqual(len(list(self.root.glob("*_complete*.mp4"))), 1)

    def test_segment_paths_cannot_read_files_outside_the_capture_folder(self):
        self.video_part(self.video)
        self.manifest((self.video, 0, 320, 180))
        manifest_path = Path(str(self.video) + ".segments.json")
        for path in ("../private.mp4", "subfolder/private.mp4", r"..\private.mp4"):
            metadata = json.loads(manifest_path.read_text())
            metadata["segments"][0]["path"] = path
            manifest_path.write_text(json.dumps(metadata))
            with self.subTest(path=path), self.assertRaises(ValueError):
                recording_media.normalize_recording_segments(str(self.video))

    def test_positive_audio_clock_offset_pads_start_and_preserves_full_video(self):
        self.video_part(self.video, duration=2)
        audio = self.make_audio(offset=0.4, tone_start=0.2, tone_end=1.0)
        Path(str(self.video) + ".events").write_text('{"t": 1.0, "text": "A eliminated B"}\n')
        Path(str(self.video) + ".endgame").write_text("1.8")
        original = hashlib.sha256(self.video.read_bytes()).hexdigest()
        review = video_processor._prepare_recording_media(str(self.video))
        signal = self.decoded_audio(review)
        self.assertLess(self.rms(signal, 0.1, 0.45), 0.005)
        self.assertGreater(self.rms(signal, 0.7, 1.0), 0.2)
        self.assertLess(self.rms(signal, 1.65, 1.9), 0.005)
        self.assertAlmostEqual(recording_media._probe(Path(review))["duration"], 2, delta=0.05)
        self.assertTrue(audio.exists())
        self.assertEqual(hashlib.sha256(self.video.read_bytes()).hexdigest(), original)
        self.assertEqual(video_processor._load_combat_events(review), [{"t": 1.0, "text": "A eliminated B"}])
        self.assertEqual(video_processor._read_endgame_ts(review), 1.8)
        self.assertEqual(video_processor._prepare_recording_media(str(self.video)), review)

    def test_negative_audio_clock_offset_trims_samples_before_video_zero(self):
        self.video_part(self.video, duration=2)
        self.make_audio(offset=-0.4)
        review = video_processor._prepare_recording_media(str(self.video))
        signal = self.decoded_audio(review)
        self.assertGreater(self.rms(signal, 0.1, 0.3), 0.2)
        self.assertLess(self.rms(signal, 0.6, 0.9), 0.005)
        self.assertAlmostEqual(recording_media._probe(Path(review))["duration"], 2, delta=0.05)

    def test_local_events_and_hud_on_delayed_video_match_the_original_frames(self):
        from app.alpha.hud_detector import HUDDetector
        from app.alpha.processor import AlphaProcessor
        bare = self.root / "video-only.mp4"
        ff = ["ffmpeg", "-y", "-v", "error", "-threads", "1", "-filter_threads", "1"]
        def media(*args):
            return subprocess.run([*ff, *map(str, args)], check=True, capture_output=True, timeout=15).stdout
        media("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=8:duration=12",
              "-c:v", "libx264", "-threads", "1", "-g", "1", "-bf", "0", bare)
        media("-itsoffset", "2.25", "-i", bare, "-f", "lavfi", "-i", "sine=duration=15",
              "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", self.video)
        self.assertEqual(video_processor.video_playback_start(str(self.video)), 2.25)
        detector = HUDDetector.__new__(HUDDetector)
        def sampled(source):
            return [p.read_bytes() for _, batch in detector._frame_batches(str(source), 1, str(self.root), private_scan=True)
                    for p in batch]
        self.assertEqual(sampled(self.video), sampled(bare))
        def frame(source, when):
            return media("-ss", when, "-i", source, "-map", "0:v:0", "-frames:v", "1",
                         "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions.begin() as db:
            db.add(Run(id=1, kills=0, survived=True))
        data = {"grade": "C", "summary": "fixture", "highlights": [
            {"timestamp_seconds": 5, "duration_seconds": 4, "type": "combat"},
            {"timestamp_seconds": 1, "duration_seconds": 4, "type": "extraction"},
        ]}
        # Local events begin at video zero. Model timestamps already refer to the movie.
        for mode, fallback in (("alpha", False), ("hybrid", False), ("hybrid", True), ("claude", False)):
            local = mode != "claude" and not fallback
            with self.subTest(mode=mode, fallback=fallback), patch("app.database.SessionLocal", sessions), \
                    patch("app.api.settings_api.get_config_value", return_value=mode), \
                    patch.object(AlphaProcessor, "__init__", return_value=None), \
                    patch.object(AlphaProcessor, "process_phase2", return_value=data,
                                 side_effect=RuntimeError("local unavailable") if fallback else None), \
                    patch.object(video_processor, "analyze_video_phase2", return_value=data) as cloud, \
                    patch.object(video_processor, "update_run_phase2", wraps=video_processor.update_run_phase2) as save:
                result = video_processor.process_recording_phase2(str(self.video), str(self.root), 1)
                self.assertEqual(result["status"], "success", result)
                self.assertEqual(cloud.called, not local)
                self.assertEqual(save.call_args.args[1]["highlights"][0]["timestamp_seconds"], 7.25 if local else 5)
                self.assertEqual(frame(result["clips"][0], 0), frame(bare, 5 if local else 2.75))
                if local:
                    self.assertEqual(video_processor.video_playback_start(result["clips"][1]), 0)
        self.assertEqual(data["highlights"][0]["timestamp_seconds"], 5)

    def test_highlight_audio_uses_aligned_embedded_track_despite_raw_sidecar(self):
        self.video_part(self.video, duration=2)
        audio = self.make_audio(offset=0.4, tone_start=0.2, tone_end=1.0)
        review = video_processor._prepare_recording_media(str(self.video))
        # Even a conflicting conventional WAV beside the review cannot replace
        # its embedded clock-aligned track.
        shutil.copy2(audio, video_processor._sidecar_audio_path(review))
        signal = AudioAnalyzer().extract_audio(review)
        self.assertIsNotNone(signal)
        self.assertLess(self.rms(signal, 0.1, 0.45), 0.005)
        self.assertGreater(self.rms(signal, 0.7, 1.0), 0.2)

    def test_active_audio_writer_defers_media_and_analysis(self):
        self.video_part(self.video)
        audio = self.make_audio()
        Path(str(audio) + ".recording").touch()
        with patch.object(video_processor, "analyze_video_phase2") as cloud, \
             patch.object(recording_media, "normalize_recording_segments") as normalize:
            result = video_processor.process_recording_phase2(str(self.video), str(self.root), 1)
        self.assertEqual(result["status"], "awaiting_audio")
        cloud.assert_not_called()
        normalize.assert_not_called()
        self.assertFalse(Path(str(self.video) + ".p2done").exists())

    def test_phase2_analyzes_review_and_keeps_canonical_identity_completion_and_overrides(self):
        from app.alpha.processor import AlphaProcessor
        from app.api import settings_api
        self.video_part(self.video, duration=2)
        self.make_audio(offset=0.4)
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            run = Run(capture_source=None, recording_path=str(self.video),
                      grade="S", summary="My report", field_overrides={"grade": True, "summary": True})
            db.add(run)
            db.commit()
            run_id = run.id
        with patch("app.database.SessionLocal", sessions), \
             patch.object(settings_api, "get_config_value", return_value="alpha"), \
             patch.object(AlphaProcessor, "__init__", return_value=None), \
             patch.object(AlphaProcessor, "process_phase2", return_value={"grade": "C", "summary": "Automatic", "highlights": []}) as analyze, \
             patch.object(video_processor, "analyze_video_phase2") as cloud:
            result = video_processor.process_recording_phase2(str(self.video), str(self.root), run_id)
        self.assertEqual(result["status"], "success", result)
        self.assertNotEqual(result["recording_path"], str(self.video))
        self.assertEqual(analyze.call_args.kwargs["video_path"], result["recording_path"])
        self.assertIsNone(analyze.call_args.kwargs["audio_path"])
        cloud.assert_not_called()
        with sessions() as db:
            run = db.get(Run, run_id)
            self.assertEqual(run.capture_source, str(self.video))
            self.assertEqual(run.recording_path, result["recording_path"])
            self.assertEqual((run.grade, run.summary), ("S", "My report"))
        self.assertTrue(Path(str(self.video) + ".p2done").exists())
        completed = json.loads(Path(str(self.video) + ".p2done").read_text())
        with sessions() as db:
            self.assertEqual(completed["stats_fingerprint"], video_processor._phase2_stats_fingerprint(db.get(Run, run_id)))
        self.assertFalse(Path(result["recording_path"] + ".p2done").exists())
        engine.dispose()

    def test_stats_correction_during_analysis_retries_without_saving_stale_report(self):
        from app.alpha.processor import AlphaProcessor
        from app.api import settings_api
        self.video_part(self.video)
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            run = Run(capture_source=str(self.video), kills=1)
            db.add(run)
            db.commit()
            run_id = run.id

        def correct_during_analysis(*args, **kwargs):
            with sessions() as db:
                db.get(Run, run_id).kills = 2
                db.commit()
            return {"grade": "C", "summary": "Based on the old stats", "highlights": []}

        with patch("app.database.SessionLocal", sessions), \
             patch.object(settings_api, "get_config_value", return_value="alpha"), \
             patch.object(AlphaProcessor, "__init__", return_value=None), \
             patch.object(AlphaProcessor, "process_phase2", side_effect=correct_during_analysis), \
             patch.object(video_processor, "update_run_phase2") as save:
            result = video_processor.process_recording_phase2(str(self.video), str(self.root), run_id)
        self.assertEqual(result["status"], "stats_changed")
        save.assert_not_called()
        self.assertFalse(Path(str(self.video) + ".p2done").exists())
        with sessions() as db:
            self.assertEqual(db.get(Run, run_id).kills, 2)
            self.assertIsNone(db.get(Run, run_id).summary)
        engine.dispose()

    def test_scorecard_correction_while_cut_parked_preserves_existing_gallery_and_report(self):
        from app.processing_control import processing_work
        from app.alpha.processor import AlphaProcessor
        from sqlalchemy.pool import NullPool

        self.video_part(self.video)
        engine = create_engine("sqlite:///" + (self.root / "evidence.db").as_posix(), poolclass=NullPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            db.add(Run(id=1, kills=1, survived=True, summary="Existing report", viewed=True))
            db.commit()
        tag = "20260101_000000"
        public = self.root / f"run_{tag}" / f"clip_{tag}_combat_1.mp4"
        public.parent.mkdir()
        public.write_bytes(b"existing clip")
        match = threading.Event()
        parked = threading.Event()
        resume = threading.Event()

        def checkpoint():
            if match.is_set():
                parked.set()
                if not resume.wait(5):
                    raise AssertionError("mock match did not end")

        def finish_cut(_source, staging, highlights, run_timestamp, *, video_start_seconds=0.0):
            new_clip = Path(staging) / public.parent.name / public.name
            new_clip.parent.mkdir()
            new_clip.write_bytes(b"cut with old evidence")
            match.set()
            return [str(new_clip)]

        def process():
            with processing_work(checkpoint, match.is_set):
                return video_processor.process_recording_phase2(str(self.video), str(self.root), 1)

        with patch("app.database.SessionLocal", sessions), \
             patch("app.api.settings_api.get_config_value", return_value="alpha"), \
             patch.object(AlphaProcessor, "__init__", return_value=None), \
             patch.object(AlphaProcessor, "process_phase2", return_value={
                 "grade": "A", "summary": "Outdated report", "highlights": [{"type": "combat"}],
             }), patch.object(video_processor, "cut_clips", side_effect=finish_cut), ThreadPoolExecutor(1) as pool:
            future = pool.submit(process)
            try:
                self.assertTrue(parked.wait(5))
                self.assertEqual(public.read_bytes(), b"existing clip")
                with sessions.begin() as db:
                    db.get(Run, 1).kills = 2
            finally:
                match.clear()
                resume.set()
            result = future.result(5)
        self.assertEqual(result["status"], "stats_changed")
        self.assertFalse(result["clips"])
        self.assertEqual(public.read_bytes(), b"existing clip")
        self.assertFalse(Path(str(self.video) + ".p2done").exists())
        self.assertEqual(list(self.root.glob(".runlog-highlights-*")), [])
        with sessions() as db:
            run = db.get(Run, 1)
            self.assertEqual((run.kills, run.grade, run.summary, run.viewed),
                             (2, None, "Existing report", True))


class Phase2QueueTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.engine = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        self.engine._running = True
        self.engine._processing_gate_active = Mock(return_value=False)
        self.engine._update_processing_item = Mock()
        self.engine.remove_processing_item = Mock()
        self.engine._p2_executor = Mock()
        self.video = str(self.root / "run_fixture.mp4")
        self.database = create_engine("sqlite:///" + (self.root / "queue.db").as_posix())
        Base.metadata.create_all(self.database)
        self.sessions = sessionmaker(bind=self.database)
        with self.sessions() as db:
            db.add_all([Run(id=1), Run(id=2)])
            db.commit()
        self.database_patch = patch("app.database.SessionLocal", self.sessions)
        self.database_patch.start()
        self.addCleanup(self.database_patch.stop)
        self.addCleanup(self.database.dispose)

    def tearDown(self):
        self.database.dispose()
        self.directory.cleanup()

    def test_concurrent_retries_submit_one_worker_and_one_waiting_entry(self):
        with ThreadPoolExecutor(max_workers=8) as callers:
            list(callers.map(lambda _: self.engine._submit_phase2(self.video, 1), range(80)))
        self.assertEqual(self.engine._p2_executor.submit.call_count, 1)
        self.assertEqual(self.engine._p2_active, 1)
        self.assertEqual(len(self.engine._p2_processing), 1)
        second = str(self.root / "second.mp4")
        with ThreadPoolExecutor(max_workers=8) as callers:
            list(callers.map(lambda _: self.engine._submit_phase2(second, 2), range(80)))
        self.assertEqual(self.engine._p2_waiting, [(second, 2)])
        self.engine._p2_finished(self.video, 1)
        self.assertEqual(self.engine._p2_executor.submit.call_count, 2)
        self.assertEqual(self.engine._p2_active, 1)
        self.assertEqual(self.engine._p2_waiting, [])

    def test_owned_wav_waits_then_retries_after_close_without_duplicate_or_spin(self):
        marker = Path(video_processor._sidecar_audio_path(self.video) + ".recording")
        marker.touch()
        with patch("app.capture.time.monotonic", return_value=100):
            for _ in range(10):
                self.engine._submit_phase2(self.video, 1)
        self.assertEqual(self.engine._p2_waiting, [(self.video, 1)])
        self.engine._p2_executor.submit.assert_not_called()
        with patch("app.capture.time.monotonic", return_value=101):
            self.engine._drain_p2_waiting()
        marker.unlink()
        with patch("app.capture.time.monotonic", return_value=101.5):
            self.engine._drain_p2_waiting()
        self.engine._p2_executor.submit.assert_not_called()
        with patch("app.capture.time.monotonic", return_value=102.1):
            self.engine._drain_p2_waiting()
            self.engine._drain_p2_waiting()
        self.engine._p2_executor.submit.assert_called_once()
        self.assertEqual(self.engine._p2_waiting, [])

    def test_late_duplicate_after_success_reuses_canonical_completion(self):
        Path(self.video).touch()
        review = self.root / "run_fixture_complete.mp4"
        review.touch()
        run = SimpleNamespace(id=1, grade="A", summary="Completed report", kills=2)
        Path(self.video + ".p2done").write_text(json.dumps({
            "run_id": 1, "recording_path": str(review),
            "stats_fingerprint": video_processor._phase2_stats_fingerprint(run),
        }))
        with patch("app.database.SessionLocal") as sessions:
            sessions.return_value.__enter__.return_value.get.return_value = run
            self.engine._submit_phase2(self.video, 1)
        self.engine._p2_executor.submit.assert_not_called()
        self.engine.remove_processing_item.assert_called_once_with(Path(self.video).name)
        self.assertEqual(self.engine._p2_active, 0)

    def test_completed_marker_cannot_hide_an_invalidated_or_changed_report(self):
        Path(self.video).touch()
        run = SimpleNamespace(id=1, grade="A", summary="Old report", kills=2)
        Path(self.video + ".p2done").write_text(json.dumps({
            "run_id": 1, "recording_path": self.video,
            "stats_fingerprint": video_processor._phase2_stats_fingerprint(run),
        }))
        for grade, summary, kills in ((None, None, 2), ("A", "Old report", 3)):
            with self.subTest(grade=grade, summary=summary, kills=kills):
                run.grade, run.summary, run.kills = grade, summary, kills
                with patch("app.database.SessionLocal") as sessions:
                    sessions.return_value.__enter__.return_value.get.return_value = run
                    self.engine._submit_phase2(self.video, 1)
                self.assertEqual(self.engine._p2_active, 1)
                self.engine._p2_finished(self.video, 1)
        self.assertEqual(self.engine._p2_executor.submit.call_count, 2)
        self.engine.remove_processing_item.assert_not_called()

    def test_malformed_completion_object_does_not_block_retry(self):
        Path(self.video).touch()
        with self.sessions() as db:
            run = db.get(Run, 1)
            run.grade, run.summary = "A", "Existing report"
            db.commit()
        for value in ([], None, "invalid"):
            with self.subTest(value=value):
                Path(self.video + ".p2done").write_text(json.dumps(value))
                self.engine._submit_phase2(self.video, 1)
                self.assertEqual(self.engine._p2_active, 1)
                self.engine._p2_finished(self.video, 1)
        self.assertEqual(self.engine._p2_executor.submit.call_count, 3)


if __name__ == "__main__":
    unittest.main()
