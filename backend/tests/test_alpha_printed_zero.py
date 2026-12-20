"""Same-card zero recognition must retain panel ownership and complete glyphs."""
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from app.alpha.ocr_pipeline import AlphaOCR


class PrintedZeroTests(unittest.TestCase):
    def setUp(self):
        self.ocr = AlphaOCR(allow_heavy_ocr=False)
        self.zero = Image.new("L", (13, 21))
        draw = ImageDraw.Draw(self.zero)
        draw.ellipse((0, 0, 12, 20), outline=255, width=2)
        draw.line((2, 16, 10, 4), fill=255, width=2)
        self.image = Image.new("L", (800, 260))
        self.image.paste(self.zero, (307, 95))
        self.image.paste(self.zero, (307, 165))
        self.words = [
            {"text": "local#1234", "bbox": [158, 10, 252, 31]},
            {"text": "Crew Revives", "bbox": [80, 95, 210, 116]},
            {"text": "Inventory Value", "bbox": [80, 165, 230, 186]},
            {"text": "0", "bbox": [307, 165, 320, 186]},
        ]

    def read(self, words=None, image=None, *, method="winocr_anchor_crop", text=""):
        with patch.object(self.ocr, "_read_numeric_crop", return_value=(None, text, method, None)), \
                patch.object(self.ocr, "_read_aligned_stat", return_value=None):
            return self.ocr._stats_from_layout(
                image or self.image, words or self.words, "local#1234")[0]

    def test_read_requires_an_independently_recognized_local_literal_zero(self):
        source = self.read()["field_evidence"]["crew_revives"]
        self.assertEqual((source["value"], source["method"]), (0, "same_card_printed_zero"))
        self.assertEqual(source["bbox"], [307, 95, 320, 116])
        self.assertEqual(source["reference_field"], "loot_value_total")
        self.assertEqual(source["reference_bbox"], [307, 165, 320, 186])
        for token in ("O", "Q", "7", "00"):
            with self.subTest(token=token):
                words = [*self.words[:-1], {**self.words[-1], "text": token}]
                self.assertIsNone(self.read(words)["crew_revives"])
        for method, text in (("ocr_value_crop_conflict", "0 | 8"),
                             ("ocr_preprocessing_conflict", "0 | )"),
                             ("tesseract_labelled_anchor_row", "Crew Revives 9?")):
            with self.subTest(method=method):
                self.assertIsNone(self.read(method=method, text=text)["crew_revives"])

    def test_wrong_player_and_neighbor_only_references_abstain(self):
        other = {"text": "other#1234", "bbox": [540, 10, 634, 31]}
        for words in ([{**other, "bbox": self.words[0]["bbox"]}, *self.words[1:]],
                      [*self.words[:-1], other, {"text": "Inventory Value", "bbox": [500, 165, 650, 186]},
                       {"text": "0", "bbox": [705, 165, 718, 186]}]):
            with self.subTest(words=words):
                self.assertIsNone(self.read(words).get("crew_revives"))

    def test_blank_clipped_icons_and_different_digits_cannot_match(self):
        for shape in ("blank", "clipped", "6", "8", "9", "slashed icon", "extra digit"):
            with self.subTest(shape=shape):
                image = self.image.copy()
                image.paste(0, (280, 89, 330, 125))
                digit = Image.new("L", (13, 21))
                draw = ImageDraw.Draw(digit)
                if shape == "clipped":
                    digit.paste(self.zero.crop((0, 5, 13, 21)), (0, 5))
                if shape in ("6", "8"):
                    draw.ellipse((0, 9, 12, 20), outline=255, width=2)
                    draw.arc((0, 0, 12, 18), 160, 290, fill=255, width=2)
                if shape in ("8", "9"):
                    draw.ellipse((0, 0, 12, 10), outline=255, width=2)
                    draw.arc((0, 3, 12, 20), 0, 90, fill=255, width=2)
                if shape == "slashed icon":
                    draw.ellipse((0, 4, 12, 16), outline=255, width=2)
                    draw.line((2, 14, 10, 6), fill=255, width=2)
                if shape == "extra digit":
                    digit = self.zero
                    image.paste(self.zero, (290, 95))
                image.paste(digit, (307, 95))
                self.assertIsNone(self.read(image=image)["crew_revives"])
