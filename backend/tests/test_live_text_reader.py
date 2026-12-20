"""The live reader only needs text, and owns its Windows engine on its thread."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from PIL import Image
from app.detection import ocr


@unittest.skipUnless(ocr._WINOCR_AVAILABLE, "Windows OCR projection required")
class LiveTextReaderTests(unittest.TestCase):
    def setUp(self):
        self._replace("_live_reader", threading.local())
        self.engines = self._replace("OcrEngine", MagicMock())
        self.legacy = self._replace("_legacy_winocr", Mock())
        self._replace("Language", lambda language: language)
        self.writer = self._replace("DataWriter", MagicMock())
        self.bitmap = self._replace("SoftwareBitmap", MagicMock())
        self.image = Image.new("RGB", (2, 3), (17, 18, 19))
        self.result = SimpleNamespace(text="RUN COMPLETE", lines=[SimpleNamespace(text="RUN"), SimpleNamespace(text="COMPLETE")])
        self.engine = self.engines.try_create_from_language.return_value
        self.engine.recognize_async.return_value.get.return_value = self.result

    def _replace(self, name, value):
        substitute = patch.object(ocr, name, value)
        substitute.start()
        self.addCleanup(substitute.stop)
        return value

    def test_preserves_rgba_pixels_and_line_breaks_and_reuses_reader(self):
        for _ in range(2):
            self.assertEqual(ocr._winocr_sync(self.image, "en"),
                             {"text": "RUN COMPLETE", "lines": [{"text": "RUN"}, {"text": "COMPLETE"}]})
        self.engines.try_create_from_language.assert_called_once_with("en")
        writer = self.writer.return_value.__enter__.return_value
        writer.write_bytes.assert_called_with(self.image.convert("RGBA").tobytes())
        self.bitmap.create_copy_from_buffer.assert_called_with(
            writer.detach_buffer.return_value, ocr.BitmapPixelFormat.RGBA8, 2, 3)
        self.assertEqual(self.bitmap.create_copy_from_buffer.return_value.__exit__.call_count, 2)
        self.legacy.assert_not_called()

    def test_each_thread_owns_its_engine(self):
        meeting = threading.Barrier(2)
        def read_pair():
            meeting.wait(3)
            ocr._winocr_sync(self.image, "en")
            ocr._winocr_sync(self.image, "en")
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(read_pair) for _ in range(2)]
            for future in futures:
                future.result(5)
        self.assertEqual(self.engines.try_create_from_language.call_count, 2)
        self.legacy.assert_not_called()

    def test_failed_native_operation_uses_existing_reader_and_recreates_engine(self):
        self.engine.recognize_async.side_effect = OSError("engine unavailable")
        self.assertIs(ocr._winocr_sync(self.image, "en"), self.legacy.return_value)
        self.engine.recognize_async.side_effect = None
        self.assertEqual(ocr._winocr_sync(self.image, "en")["text"], "RUN COMPLETE")
        self.assertEqual(self.engines.try_create_from_language.call_count, 2)
        self.legacy.assert_called_once_with(self.image, "en")

    def test_older_projection_falls_back_once_per_thread(self):
        self.engine.recognize_async.return_value = object()
        for _ in range(2):
            self.assertIs(ocr._winocr_sync(self.image, "en"), self.legacy.return_value)
        self.assertEqual(self.legacy.call_count, 2)
        self.engine.recognize_async.assert_called_once()
