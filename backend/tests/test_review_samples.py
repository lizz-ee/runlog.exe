"""Ownership, fallback and validation for shared full-review/HUD sampling."""
import gc
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import review_samples as review
from app.alpha import hud_detector
from app.capture import AutoCapture
from app.processing_control import ProcessingCancelled, processing_work


class ReviewSamplesTests(unittest.TestCase):
    def test_compact_queue_owns_the_encoded_file_and_publishes_atomically(self):
        candidate = review.ReviewSamples()
        self.addCleanup(candidate.close)
        self.assertTrue(candidate.reserve(self.source))
        raw = candidate.file
        raw.write(b"validated samples")
        jpeg = b"\xff\xd8" + bytes(6000) + b"\xff\xd9"

        def encode(cmd, *, input_file, output_file, **kwargs):
            self.assertIs(input_file, raw)
            self.assertIn("tile=10x30", cmd)
            output_file.write(jpeg)
            return Mock()

        with patch.object(review, "run_media", side_effect=encode):
            candidate._pack_grid()
        self.assertTrue(raw.closed)
        self.assertEqual(candidate.jpeg_size, len(jpeg))
        public = self.source.with_suffix(".jpg")
        public.write_bytes(b"previous")
        with patch.object(review, "checkpoint", side_effect=ProcessingCancelled()), self.assertRaises(ProcessingCancelled):
            candidate.publish_jpeg(public)
        self.assertEqual(public.read_bytes(), b"previous")
        self.assertFalse(list(public.parent.glob(".runlog-*.jpg")))
        candidate.publish_jpeg(public)
        self.assertEqual(public.read_bytes(), jpeg)

    def test_failed_compaction_leaves_validated_samples_available(self):
        candidate = review.ReviewSamples()
        self.addCleanup(candidate.close)
        self.assertTrue(candidate.reserve(self.source))
        raw = candidate.file
        raw.write(b"validated samples")
        for error in (RuntimeError("encoder unavailable"), None):
            with self.subTest(error=error), patch.object(review, "run_media", side_effect=error):
                candidate._pack_grid()
                self.assertIs(candidate.file, raw)
                self.assertFalse(raw.closed)
                self.assertEqual(candidate.jpeg_size, 0)
                raw.seek(0)
                self.assertEqual(raw.read(), b"validated samples")

    def test_compact_review_keeps_fps_for_duplicate_vfr_bins_and_shares_the_thumbnail_scale(self):
        from app.clip_samples import compact_review_graph
        w = SimpleNamespace(pts=[0, 21, 41, 50], time_base=Fraction(1,10))
        plan = SimpleNamespace(selected_pts=(0,21,41,50))
        graph, clock = compact_review_graph(w, plan, 0, 4, 0, 2, .5, [0,41])
        self.assertEqual(clock, [])
        self.assertIn("[h]fps=1", graph)
        self.assertEqual(graph.count("scale=384:-1:"), 1)
        self.assertTrue(graph.startswith("[0:v:0]hwdownload,format=nv12,split"))
        w.pts = list(range(0, 51, 2))
        plan.selected_pts = tuple(w.pts)
        graph, clock = compact_review_graph(w, plan, 0, 4, 0, 2, .5, [])
        self.assertEqual(clock, ["-r","1","-fps_mode","cfr"])
        self.assertIn("settb=1,setpts=N", graph)
        self.assertNotIn("[cliptiles]", graph)

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.source = Path(scratch.name) / "run.mp4"
        self.source.write_bytes(b"recording")
        self.info = self.enterContext(patch.object(review, "sampling_info", return_value={
            "streams": [{"width": 2560, "height": 1440}], "format": {"duration": "240.0"},
        }))
        self.space = self.enterContext(patch.object(review.shutil, "disk_usage", return_value=SimpleNamespace(free=300*1024**2)))

    def test_low_disk_bad_metadata_or_existing_preview_declines_collection(self):
        candidate = review.ReviewSamples()
        self.space.return_value.free = 100 * 1024**2
        self.assertFalse(candidate.reserve(self.source))
        self.space.return_value.free = 300 * 1024**2
        for field, value in (("width", None), ("height", float("inf")), ("height", "unknown")):
            with self.subTest(field=field, value=value):
                self.info.return_value["streams"] = [{"width": 2560, "height": 1440, field: value}]
                self.assertFalse(candidate.reserve(self.source))
        self.info.return_value["streams"] = [{"width": 2560, "height": 1440}]
        for duration in (None, float("inf"), "unknown", "99"):
            self.info.return_value["format"]["duration"] = duration
            self.assertFalse(candidate.reserve(self.source))
        self.info.return_value["format"]["duration"] = "240"
        self.source.with_name("run_sprite.jpg").write_bytes(bytes(5001))
        self.source.with_name("run_sprite.json").write_text("{}")
        self.assertFalse(candidate.reserve(self.source))
        self.assertIsNone(candidate.file)

    def test_three_outstanding_samples_per_process_releases_slot_and_handles(self):
        holders = [review.ReviewSamples() for _ in range(4)]
        for candidate in holders:
            self.addCleanup(candidate.close)
        for candidate in holders[:3]:
            self.assertTrue(candidate.reserve(self.source))
            self.assertFalse(candidate.reserve(self.source))
        self.assertFalse(holders[3].reserve(self.source))
        old_file = holders[0].file
        holders[0].close()
        self.assertTrue(old_file.closed)
        self.assertTrue(holders[3].reserve(self.source))
        holders[3].ready = True
        self.assertTrue(holders[3].matches(self.source, 240))
        self.source.write_bytes(b"replacement")
        self.assertFalse(holders[3].matches(self.source, 240))

    def test_duplicate_and_abandoned_preview_closures_release_their_file(self):
        for queued in (False, True):
            pending = []
            def schedule(_path, generate, **kwargs):
                if queued:
                    pending.append(generate)
            with self.subTest(queued=queued), review.collecting_review_samples():
                candidate = review.current_review_samples()
                self.assertTrue(candidate.reserve(self.source))
                candidate.ready = True
                handle = candidate.file
                AutoCapture._generate_recording_assets(SimpleNamespace(_run_asset_job=schedule), str(self.source))
                del candidate
            gc.collect()
            self.assertEqual(handle.closed, not queued)
            pending.clear()
            gc.collect()
            self.assertTrue(handle.closed)

    def test_fragment_rejects_short_or_wrong_geometry(self):
        header = b"YUV4MPEG2 W384 H1 F1:1 Ip A1:1 C420jpeg\n"
        frame = b"FRAME\n" + bytes(384 + 2*192)
        self.assertEqual(review._part_header(BytesIO(header + 2*frame), 2), (header, len(frame)))
        self.assertIsNone(review._part_header(BytesIO(header + frame), 2))
        self.assertIsNone(review._part_header(BytesIO(header.replace(b"H1 ", b"Hbad ") + frame), 1))

    def test_low_private_hud_uses_standard_entropy_and_manual_export_preserves_jpegs(self):
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        decoder = Mock(return_value=SimpleNamespace(returncode=0))
        root = str(self.source.parent)
        with patch.object(hud_detector, "_can_batch_frames", return_value=False), \
                patch.object(hud_detector, "decode_options", return_value=None), \
                patch.object(hud_detector, "run_media", decoder), \
                patch("app.api.settings_api.get_config_value", return_value="low"), \
                processing_work(lambda: None, lambda: False):
            list(detector._frame_batches(str(self.source), 1, root, private_scan=True))
            self.assertIn("-huffman", decoder.call_args.args[0])
            list(detector._frame_batches(str(self.source), 1, root))
            self.assertNotIn("-huffman", decoder.call_args.args[0])
