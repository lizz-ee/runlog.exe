"""The disposable Tesseract reader preserves CLI output and optional fallback."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from app.alpha import easyocr_worker as worker, ocr_pipeline as ocr, tesseract_native as native
from app.processing_control import ProcessingCancelled, processing_work


@unittest.skipUnless(ocr.TESSERACT_AVAILABLE, "Tesseract CLI unavailable")
class ScorecardTesseractTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("L", (180, 60), 255)
        self.addCleanup(self.image.close)

    def test_worker_failure_falls_back_once_for_this_scorecard(self):
        with patch("app.api.settings_api.get_config_value", return_value="low"), \
             patch.object(native, "installed_library", return_value="test-dll"), \
             patch.object(worker, "read_tesseract", side_effect=RuntimeError("reader unavailable")) as request, \
             patch.object(worker, "release") as release, \
             patch.object(ocr.pytesseract, "image_to_string", return_value="CLI") as cli, \
             processing_work(lambda: None, lambda: False), ocr.scorecard_reader():
            for _ in range(2):
                self.assertEqual(ocr._tesseract_text(self.image, config="--psm 7"), "CLI")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(cli.call_count, 2)
        release.assert_called_with(library="test-dll")
        self.assertIsNone(ocr._scorecard_library.get())

    def test_other_configs_and_images_keep_the_cli_and_cancellation_propagates(self):
        with patch("app.api.settings_api.get_config_value", return_value="low"), \
             patch.object(native, "installed_library", return_value="test-dll"), \
             patch.object(worker, "read_tesseract", side_effect=ProcessingCancelled()) as request, \
             patch.object(worker, "release") as release, \
             patch.object(ocr.pytesseract, "image_to_string", return_value="CLI") as cli, \
             processing_work(lambda: None, lambda: False), ocr.scorecard_reader():
            self.assertEqual(ocr._tesseract_text(self.image, config="--psm 13"), "CLI")
            with self.image.convert("RGB") as colored:
                self.assertEqual(ocr._tesseract_text(colored, config="--psm 7"), "CLI")
            with self.assertRaises(ProcessingCancelled):
                ocr._tesseract_text(self.image, config="--psm 7")
            request.assert_called_once()
            self.assertEqual(cli.call_count, 2)
        release.assert_called_once_with(library="test-dll")

    def test_defaults_per_crop_match_real_cli_for_text_digits_and_empty_image(self):
        library = native.installed_library(ocr.pytesseract.pytesseract.tesseract_cmd)
        if not library:
            self.skipTest("Standard Tesseract 5 system installation unavailable")
        text = self.image.copy()
        self.addCleanup(text.close)
        ImageDraw.Draw(text).text((3, 3), "RUN LOG 100", fill=0, font_size=23)
        calls = ((text, "--psm 7 -c tessedit_char_whitelist=0123456789"), (text, "--psm 7"),
                 (self.image, "--psm 10"), (text, "--psm 7"))
        try:
            with processing_work(lambda: None, lambda: False):
                for image, config in calls:
                    self.assertEqual(worker.read_tesseract(image, library, config),
                                     ocr.pytesseract.image_to_string(image, config=config))
        finally:
            worker.release(library=library)


class NativeLibrarySelectionTests(unittest.TestCase):
    def test_external_model_and_relative_executable_use_original_cli(self):
        with patch.dict("os.environ", {"TESSDATA_PREFIX": str(Path("custom-model"))}):
            self.assertIsNone(native.installed_library("C:/Program Files/Tesseract-OCR/tesseract.exe"))
        self.assertIsNone(native.installed_library("tesseract"))
        with TemporaryDirectory() as temp:
            self.assertIsNone(native.installed_library(str(Path(temp) / "tesseract.exe")))
