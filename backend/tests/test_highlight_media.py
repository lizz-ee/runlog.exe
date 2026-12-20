"""Interrupt a real FFmpeg child while its output is still being written."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app import highlight_media, video_processor
from app.processing_control import ProcessingCancelled, processing_work


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Media tools are required")
class HighlightMediaTests(unittest.TestCase):
    def test_clip_poster_and_sheet_match_independent_decodes_including_short_tail(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "source.mp4"
            ffmpeg = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-threads", "1", "-filter_threads", "1"]
            subprocess.run([*ffmpeg, "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=12:duration=8",
                            "-vf", "select='not(between(t,3.4,4.4))'", "-fps_mode", "vfr", "-g", "16",
                            "-bf", "2", "-threads", "1", "-c:v", "libx264", str(source)],
                           check=True, capture_output=True, timeout=15)
            events = [{"type": "combat", "timestamp_seconds": at, "duration_seconds": 11} for at in (0, 7)]
            clips = video_processor.cut_clips(str(source), str(folder), events, "20261121_120000")
            self.assertEqual(len(clips), 2)
            for clip, poster_time in zip(map(Path, clips), (4, 0)):
                with self.subTest(clip=clip.name):
                    reference = folder / "poster.jpg"
                    jpeg = ["-frames:v", "1", "-q:v", "5", "-threads", "1"]
                    subprocess.run([*ffmpeg, "-ss", str(poster_time), "-i", str(clip),
                                    "-vf", "scale=384:-1", *jpeg, str(reference)],
                                   check=True, capture_output=True, timeout=10)
                    self.assertEqual(clip.with_name(clip.stem + "_thumb.jpg").read_bytes(), reference.read_bytes())
                    subprocess.run([*ffmpeg, "-i", str(clip), "-vf", "fps=3.0,scale=384:-1,tile=10x4",
                                    *jpeg, str(reference)], check=True, capture_output=True, timeout=10)
                    self.assertEqual(clip.with_name(clip.stem + "_sprite.jpg").read_bytes(), reference.read_bytes())
                    self.assertEqual(json.loads(clip.with_name(clip.stem + "_sprite.json").read_text()),
                                     {"cols": 10, "rows": 4, "frames": 33})
            self.assertFalse(list(folder.rglob(".runlog-*")))

    def test_retry_rewinds_private_input_and_discards_partial_stdout(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile(buffering=0) as source, \
                tempfile.TemporaryFile(buffering=0) as output:
            marker = Path(directory) / "first-attempt"
            payload = b"complete preview samples" * 300
            source.write(payload)
            output.write(b"stale" * 4000)
            interrupted = []
            # The marker is published only after the child consumes input and writes stdout.
            script = (
                "import sys,time; from pathlib import Path; "
                "prefix = sys.stdin.buffer.read(32); sys.stdout.buffer.write(prefix); sys.stdout.flush(); "
                "marker = Path(sys.argv[1]); first = not marker.exists(); marker.touch(); "
                "time.sleep(2 if first else 0); sys.stdout.buffer.write(sys.stdin.buffer.read())"
            )
            with processing_work(lambda: None, lambda: marker.exists() and not interrupted):
                result = highlight_media.run_media(
                    [sys.executable, "-c", script, str(marker)], timeout=5, input_file=source,
                    output_file=output, on_interrupted=lambda: interrupted.append(True),
                )
            result.check_returncode()
            self.assertEqual(interrupted, [True])
            output.seek(0)
            self.assertEqual(output.read(), payload)

    def test_match_reaps_child_and_retries_only_the_unfinished_output(self):
        self.exercise_interruption(cancel=False)

    def test_dismissal_while_parked_preserves_the_previous_output(self):
        self.exercise_interruption(cancel=True)

    def exercise_interruption(self, *, cancel):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            destination = folder / "clip_old_run_combat_2.mp4"
            previous = b"previous complete clip"
            destination.write_bytes(previous)
            match = threading.Event()
            parked = threading.Event()
            resume = threading.Event()
            children = []
            errors = []
            popen = subprocess.Popen

            def start_child(*args, **kwargs):
                child = popen(*args, **kwargs)
                children.append(child)
                return child

            def checkpoint():
                if match.is_set():
                    parked.set()
                    if not resume.wait(10):
                        raise TimeoutError("Test worker was not released")
                    if cancel:
                        raise ProcessingCancelled()

            def worker():
                try:
                    with processing_work(checkpoint, match.is_set):
                        highlight_media.write_media(
                            ["ffmpeg", "-y", "-v", "error", "-re", "-f", "lavfi", "-i",
                             "testsrc2=size=96x64:rate=12:duration=2", "-threads", "1", "-c:v", "mpeg4"],
                            destination, timeout=10,
                        )
                except BaseException as error:
                    errors.append(error)

            with patch.object(highlight_media.subprocess, "Popen", side_effect=start_child):
                thread = threading.Thread(target=worker)
                thread.start()
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not list(folder.glob(".runlog-*.mp4")):
                        time.sleep(0.01)
                    self.assertTrue(list(folder.glob(".runlog-*.mp4")), errors)
                    match.set()
                    self.assertTrue(parked.wait(3), errors)
                    self.assertEqual(len(children), 1)
                    self.assertIsNotNone(children[0].poll())
                    self.assertEqual(destination.read_bytes(), previous)
                    self.assertEqual(list(folder.glob(".runlog-*")), [])
                finally:
                    match.clear()
                    resume.set()
                    thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(list(folder.glob(".runlog-*")), [])
            if cancel:
                self.assertEqual([type(error) for error in errors], [ProcessingCancelled])
                self.assertEqual(len(children), 1)
                self.assertEqual(destination.read_bytes(), previous)
            else:
                self.assertEqual(errors, [])
                self.assertEqual(len(children), 2)
                duration = subprocess.check_output(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "json", str(destination)], text=True, timeout=5,
                )
                self.assertAlmostEqual(float(json.loads(duration)["format"]["duration"]), 2.0, delta=0.1)

    def test_invalid_highlight_and_failed_copy_preserve_gallery_files(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            gallery = folder / "run_20260322_141028"
            gallery.mkdir()
            original = gallery / "clip_20260322_141028_combat_1.mp4"
            original.write_bytes(b"previous media")
            highlights = [{"type": "combat"}, {"type": "../outside"}, {"duration_seconds": float("inf")}]
            result = video_processor.cut_clips(str(folder / "missing.mp4"), directory,
                                               highlights, "20260322_141028")
            self.assertEqual(result, [])
            self.assertEqual(list(gallery.iterdir()), [original])
            self.assertEqual(original.read_bytes(), b"previous media")

    def test_partial_highlight_batch_keeps_playable_clip_and_withholds_completion(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.database import Base
        from app.models import Run

        database = create_engine("sqlite:///:memory:")
        self.addCleanup(database.dispose)
        Base.metadata.create_all(database)
        sessions = sessionmaker(bind=database)
        with sessions() as db:
            db.add(Run(id=1))
            db.commit()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "run_20260322_141028.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=2",
                 "-threads", "1", "-c:v", "mpeg4", str(source)], check=True, timeout=5,
            )
            highlights = [{"type": "combat", "timestamp_seconds": 0, "duration_seconds": 2},
                          {"type": "death", "duration_seconds": -1}]
            with patch("app.database.SessionLocal", sessions), \
                 patch("app.api.settings_api.get_config_value", return_value="claude"), \
                 patch.object(video_processor, "analyze_video_phase2", return_value={"highlights": highlights}):
                result = video_processor.process_recording_phase2(str(source), directory, 1)
            self.assertEqual(result["status"], "error", result)
            self.assertEqual(len(result["clips"]), 1, result)
            clip = Path(result["clips"][0])
            duration = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(clip)],
                text=True, timeout=5,
            )
            self.assertAlmostEqual(float(duration), 2.0, delta=0.1)
            self.assertTrue(clip.with_name(clip.stem + "_thumb.jpg").is_file())
            self.assertTrue(clip.with_name(clip.stem + "_sprite.jpg").is_file())
            self.assertFalse(Path(str(source) + ".p2done").exists())

    def test_recording_preview_parks_once_across_library_and_autosave_requests(self):
        self.exercise_preview(stop=False)

    def test_engine_stop_releases_parked_library_preview(self):
        self.exercise_preview(stop=True)

    def test_explicit_preview_with_detection_stopped_adopts_guard_on_start(self):
        self.exercise_preview(stop=False, tracking=False)

    def exercise_preview(self, *, stop, tracking=True):
        from app.capture import AutoCapture

        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            folder = Path(directory)
            engine = AutoCapture(str(folder / "recordings"), str(folder / "clips"))
            source = folder / "run_20260322_141028.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=12:duration=2",
                 "-threads", "1", "-c:v", "mpeg4", str(source)], check=True, timeout=5,
            )
            thumb = source.with_name(source.stem + "_thumb.jpg")
            thumb.write_bytes(b"previous preview" * 500)
            engine._running = tracking
            engine._p2_executor = executor
            started = threading.Event()
            parked = threading.Event()
            children = []
            popen = subprocess.Popen

            def start_child(cmd, *args, **kwargs):
                sprite = "-vf" in cmd and "tile=" in cmd[cmd.index("-vf") + 1]
                if sprite and not children:
                    cmd = [cmd[0], "-readrate", "0.5", *cmd[1:]]
                child = popen(cmd, *args, **kwargs)
                if sprite:
                    children.append(child)
                    started.set()
                return child

            def publish():
                if engine._p2_paused:
                    parked.set()

            with patch.object(highlight_media.subprocess, "Popen", side_effect=start_child), \
                 patch.object(engine, "_broadcast_status", side_effect=publish):
                engine._generate_recording_assets(str(source), background=True)
                try:
                    self.assertTrue(started.wait(5))
                    engine._running = True
                    engine._recording = True
                    engine._notify_p1_workers()
                    self.assertTrue(parked.wait(5))
                    self.assertIsNotNone(children[0].poll())
                    self.assertNotIn(source.name, engine._p2_paused)
                    engine._generate_recording_assets(str(source), background=True)
                    with processing_work(lambda: None, lambda: False):
                        engine._generate_recording_assets(str(source))
                    if stop:
                        with patch.object(engine, "_stop_recording"), patch.object(engine._recorder, "stop"), \
                             patch.object(engine, "get_status", return_value={}):
                            engine.stop()
                finally:
                    engine._recording = False
                    engine._notify_p1_workers()
                    executor.shutdown(wait=True)
                    if engine._library_asset_executor:
                        engine._library_asset_executor.shutdown(wait=True)
            self.assertFalse(engine._asset_generating)
            self.assertFalse(engine._p2_paused)
            self.assertEqual(len(children), 1 if stop else 2)
            self.assertEqual(source.with_name(source.stem + "_sprite.jpg").is_file(), not stop)
            self.assertEqual(thumb.read_bytes(), b"previous preview" * 500)
