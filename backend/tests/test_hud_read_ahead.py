"""A background decode owns tentative HUD reads until its whole batch is valid."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import highlight_media
from app import review_samples
from app.alpha import hud_detector
from app.alpha.hud_detector import _EarlyHUDReads
from app.processing_control import ProcessingCancelled, checkpoint, processing_work


class HUDReadAheadTests(unittest.TestCase):
    def test_background_color_decode_preserves_each_bgr_byte(self):
        import cv2
        import numpy as np
        with TemporaryDirectory() as tmp:
            target = str(Path(tmp) / "hud.jpg")
            pixels = np.random.default_rng(17).integers(0, 256, (69, 117, 3), dtype=np.uint8)
            self.assertTrue(cv2.imwrite(target, pixels))
            expected = cv2.imread(target)
            reader = _EarlyHUDReads(lambda _: None, lambda: False)
            with patch.object(hud_detector._background_images, "reader", reader, create=True):
                self.assertTrue(np.array_equal(expected, hud_detector._read_hud_image(target)))
                self.assertTrue(np.array_equal(expected, hud_detector._read_hud_image(target)))
                self.assertEqual(reader.image_shape, expected.shape)

    def test_private_scan_reuses_only_results_of_the_validated_attempt(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            video = folder / "run.mp4"
            video.write_bytes(b"test source")
            attempts = []
            completed = threading.Event()
            detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)

            def analyze(path):
                value = Path(path).read_bytes()[:-2].decode()
                attempts.append(value)
                if value in ("discarded", "second"):
                    completed.set()
                return {"state":value}
            detector.analyze_frame = analyze

            def decode(cmd, *, on_started, on_interrupted, output_file, **kwargs):
                target = Path(next(x for x in cmd if "frame_%04d.jpg" in str(x))).parent
                self.assertIn("-atomic_writing", cmd)
                first = target / "frame_0001.jpg"
                first.write_bytes(b"discarded\xff\xd9")
                on_started()
                self.assertTrue(completed.wait(3))
                on_interrupted()
                self.assertFalse(first.exists())
                completed.clear()
                first.write_bytes(b"first\xff\xd9")
                (target / "frame_0002.jpg").write_bytes(b"second\xff\xd9")
                on_started()
                self.assertTrue(completed.wait(3))
                header = b"YUV4MPEG2 W384 H1 F5:2 Ip A1:1 C420jpeg\n"
                output_file.write(header + (b"FRAME\n" + bytes(384 + 2 * 192)) * 300)
                return subprocess.CompletedProcess(cmd, 0)

            decoder = SimpleNamespace(download_before_sampling=True, indexed_review=True,
                                      input_args=("-hwaccel", "d3d11va"))
            info = {"streams":[{"width":384,"height":1}], "format":{"duration":"120"}}
            with processing_work(lambda:None, lambda:False), review_samples.collecting_review_samples(), \
                 patch.object(hud_detector,"_can_batch_frames",return_value=True), \
                 patch.object(hud_detector,"_expected_sample_count",return_value=2), \
                 patch.object(hud_detector,"decode_options",return_value=decoder), \
                 patch.object(review_samples,"sampling_info",return_value=info), \
                 patch("app.alpha.sparse_decode.read_window",return_value=None), \
                 patch("app.api.settings_api.get_config_value",return_value="low"), \
                 patch.object(review_samples.ReviewSamples, "_pack_grid", autospec=True) as pack_grid, \
                 patch.object(review_samples,"run_media", side_effect=decode):
                events = detector.scan_video(str(video))
            pack_grid.assert_called_once()
            self.assertEqual([(e["timestamp"],e["state"]) for e in events], [(0,"first"),(1,"second")])
            self.assertEqual(attempts, ["discarded","first","second"])
            self.assertFalse(list(folder.glob(".hud_frames_*")))

    def test_partial_jpeg_ignored_and_failed_attempt_does_not_publish(self):
        first = threading.Event()
        second = threading.Event()
        calls = []

        def analyze(path):
            data = Path(path).read_bytes()[:-2]
            calls.append(data)
            (first if data == b"first attempt" else second).set()
            return {"state": data}

        with TemporaryDirectory() as temp:
            folder = Path(temp)
            partial = folder / "frame_0001.jpg.tmp"
            image = folder / "frame_0001.jpg"
            reader = _EarlyHUDReads(analyze, lambda: False)
            self.addCleanup(reader.finish)
            partial.write_bytes(b"unfinished")
            reader.start(folder, 0, 1)
            image.write_bytes(b"incomplete JPEG")
            self.assertFalse(first.wait(.08))
            self.assertEqual(calls, [])
            partial.write_bytes(b"first attempt\xff\xd9")
            partial.replace(image)
            self.assertTrue(first.wait(3))
            reader.discard()
            self.assertEqual(reader.results, {})
            image.write_bytes(b"accepted retry\xff\xd9")
            reader.start(folder, 0, 1)
            self.assertTrue(second.wait(3))
            reader.finish()
            self.assertEqual(reader.results, {image: {"state": b"accepted retry"}})
            self.assertEqual(calls, [b"first attempt", b"accepted retry"])

    def test_media_child_reaped_while_an_inflight_read_is_busy(self):
        match = threading.Event()
        reading = threading.Event()
        release_native = threading.Event()
        parked = threading.Event()
        children = []
        real_popen = subprocess.Popen

        def capture(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        def analyze(path):
            reading.set()
            if not release_native.wait(8):
                raise TimeoutError("Test did not release the simulated native OCR call")
            checkpoint()
            return {"state": "uncommitted"}

        def gate():
            if match.is_set():
                parked.set()
                raise ProcessingCancelled()

        with TemporaryDirectory() as temp, ThreadPoolExecutor(1) as pool:
            folder = Path(temp)
            reader = _EarlyHUDReads(analyze, match.is_set)
            script = ("import time,sys; from pathlib import Path; "
                      "p=Path(sys.argv[1])/'frame_0001.jpg.tmp'; p.write_bytes(b'decoded'+bytes((255,217))); "
                      "p.replace(p.with_suffix('')); time.sleep(20)")

            def worker():
                with processing_work(gate, match.is_set):
                    try:
                        highlight_media.run_media(
                            [sys.executable, "-c", script, str(folder)], timeout=15,
                            on_started=lambda: reader.start(folder, 0, 1), on_interrupted=reader.discard)
                    finally:
                        reader.finish()

            with patch.object(subprocess, "Popen", side_effect=capture):
                work = pool.submit(worker)
                try:
                    self.assertTrue(reading.wait(4))
                    match.set()
                    # Killing the media process does not depend on Windows
                    # finishing a native read or on the worker entering gate().
                    children[0].wait(3)
                    self.assertFalse(parked.is_set())
                finally:
                    release_native.set()
                with self.assertRaises(ProcessingCancelled):
                    work.result(timeout=4)
            self.assertTrue(parked.is_set())
            self.assertEqual(reader.results, {})
            self.assertIsNone(reader.worker)
