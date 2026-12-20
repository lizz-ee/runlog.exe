"""Boundaries between background extraction and capture threads."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from app.alpha import ocr_pipeline
from app.alpha.hybrid_router import HybridRouter
from app.alpha.processor import _open_capture_image
from app.phase1_control import Phase1Cancelled, checkpoint, phase1_work


class Phase1ControlTests(unittest.TestCase):
    def test_checkpoint_is_private_to_worker_and_restored_after_unwinding(self):
        outer = Mock()
        inner = Mock(side_effect=Phase1Cancelled)
        with ThreadPoolExecutor(max_workers=1) as pool, phase1_work(outer):
            pool.submit(checkpoint).result(timeout=5)
            outer.assert_not_called()
            with self.assertRaises(Phase1Cancelled), phase1_work(inner):
                checkpoint()
            inner.assert_called_once_with()
            checkpoint()
        checkpoint()
        outer.assert_called_once_with()

    def test_cancel_precedes_screenshot_io_and_native_recognition(self):
        with Image.new("L", (20, 20)) as image:
            operations = {
                "decode": lambda: _open_capture_image(Path("nonexistent.jpg")),
                "Windows layout": lambda: ocr_pipeline._ocr_layout_sync(image),
                "Windows crop": lambda: ocr_pipeline._ocr_sync(image),
                "Tesseract": lambda: ocr_pipeline._tesseract_text(image, config="--psm 7"),
            }
            for name, operation in operations.items():
                with self.subTest(operation=name), patch.object(ocr_pipeline, "WINOCR_AVAILABLE", True):
                    with self.assertRaises(Phase1Cancelled), phase1_work(Mock(side_effect=Phase1Cancelled)):
                        operation()

    def test_cancellation_inside_a_stat_row_escapes_recognition_fallback(self):
        reader = ocr_pipeline.AlphaOCR(allow_heavy_ocr=False)
        cancel = Mock(side_effect=Phase1Cancelled)
        with Image.new("RGB", (320, 180)) as image, patch.object(reader, "_read_layout", return_value=[]):
            with self.assertRaises(Phase1Cancelled), phase1_work(cancel):
                reader.read_stats_tab(image)
        cancel.assert_called_once_with()

    def test_cancel_after_local_results_prevents_hybrid_cloud_fallback(self):
        router = HybridRouter(mode="hybrid")
        router._alpha = Mock()
        router._alpha.process_run.return_value = {}

        def cancel_if_local_finished():
            if router._alpha.process_run.called:
                raise Phase1Cancelled()

        with patch.object(router, "_targeted_claude_call") as cloud:
            with self.assertRaises(Phase1Cancelled), phase1_work(cancel_if_local_finished):
                router.process_run(Path("."))
        router._alpha.process_run.assert_called_once()
        cloud.assert_not_called()
