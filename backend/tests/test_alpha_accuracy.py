"""Recognition regressions using synthetic OCR boxes and isolated image fixtures."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import subprocess
import sys
import json
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image

from app.alpha.hybrid_router import CRITICAL_FIELDS, HybridRouter
from app.alpha.highlight_detector import HighlightDetector
from app.alpha.hud_detector import HUDDetector
from app.alpha.ocr_pipeline import AlphaOCR, field_evidence
from app.alpha.processor import AlphaProcessor
from app.alpha.templates import TemplateEngine


def result_words(left=800, top=300, scale=1, runner="0", outcome="EXFILTRATED"):
    words = []

    def add(text, x, y, width):
        words.append({"text": text, "bbox": [round(x), round(y),
                                              round(x + width * scale), round(y + 25 * scale)]})

    add(outcome, left + 100 * scale, top - 100 * scale, 220)
    for index, (label, value) in enumerate([
        ("Combatant Eliminations", "7"), ("Runner Eliminations", runner),
        ("Crew Revives", "1"), ("Inventory Value", "1,240"), ("Run Time", "05:30"),
    ]):
        y = top + index * 55 * scale
        add(label, left, y, 300)
        if value is not None:
            add(value, left + 450 * scale, y, 110)
    return words


class OCRAccuracyTests(unittest.TestCase):
    def setUp(self):
        self.ocr = AlphaOCR()
        self.image = Image.new("RGB", (1920, 1080))

    def read(self, words, player_gamertag=None):
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words):
            return self.ocr.read_stats_tab(self.image, player_gamertag=player_gamertag)

    def test_moved_and_scaled_panels_keep_explicit_zero_and_evidence(self):
        for left, top, scale in [(80, 300, 1), (950, 450, 0.75), (400, 250, 1.2)]:
            with self.subTest(left=left, top=top, scale=scale):
                result = self.read(result_words(left, top, scale))
                self.assertTrue(result["survived"])
                self.assertEqual(result["runner_eliminations"], 0)
                self.assertEqual(result["kills"], 7)
                self.assertEqual(result["duration_seconds"], 330)
                self.assertEqual(result["loot_value_total"], 1240)
                evidence = result["field_evidence"]["runner_eliminations"]
                self.assertEqual(evidence["status"], "observed")
                self.assertEqual(evidence["raw_text"], "0")
                self.assertEqual(evidence["bbox"][0], round(left + 450 * scale))
                self.assertIsNone(evidence["confidence"])

    def test_elimination_stat_labels_cannot_declare_death(self):
        words = result_words(outcome="RESULTS")
        self.assertIsNone(self.read(words)["survived"])

    def test_profile_outcome_aliases_are_matched_as_complete_phrases(self):
        self.assertTrue(self.read(result_words(outcome="EXIT SUCCESSFUL"))["survived"])
        self.assertFalse(self.read(result_words(outcome="NEURAL LINK SEVERED"))["survived"])

    def test_blank_recognition_keeps_unknown_values(self):
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=[]), \
                patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", False):
            result = self.ocr.read_stats_tab(self.image)
        self.assertIsNone(result["runner_eliminations"])
        self.assertIsNone(result["loot_value_total"])
        self.assertIsNone(result["kills"])
        self.assertEqual(result["field_evidence"]["runner_eliminations"]["status"], "unknown")

    def test_missing_local_value_cannot_borrow_a_squadmate_value(self):
        words = (result_words(50, 300, 0.8, runner="4")
                 + result_words(650, 300, 0.8, runner=None)
                 + result_words(1250, 300, 0.8, runner="9"))
        words.append({"text": "self#1234", "bbox": [850, 100, 1000, 125]})
        with patch.object(self.ocr, "_read_numeric_crop", return_value=(None, "", "unreadable", None)):
            result = self.read(words, player_gamertag="self#1234")
        self.assertIsNone(result["runner_eliminations"])
        self.assertIsNone(result["kills"])

    def test_ambiguous_two_column_layout_abstains(self):
        result = self.read(result_words(50, 300, 0.8) + result_words(1000, 300, 0.8))
        self.assertIsNone(result["survived"])
        self.assertIsNone(result["combatant_eliminations"])

    def test_three_columns_without_confirmed_identity_abstain(self):
        result = self.read(result_words(50, 300, 0.8, runner="4")
                           + result_words(650, 300, 0.8, runner="2")
                           + result_words(1250, 300, 0.8, runner="9"))
        self.assertIsNone(result["runner_eliminations"])

    def test_confirmed_gamertag_identifies_player_and_retains_identity_evidence(self):
        words = (result_words(50, 300, 0.8, runner="4")
                 + result_words(650, 300, 0.8, runner="2")
                 + result_words(1250, 300, 0.8, runner="9"))
        words.append({"text": "self#1234", "bbox": [1450, 100, 1600, 125]})
        result = self.read(words, player_gamertag="self#1234")
        self.assertEqual(result["runner_eliminations"], 9)
        identity = result["field_evidence"]["player_gamertag"]
        self.assertEqual(identity["method"], "winocr_player_identity")
        self.assertEqual(identity["bbox"], [1450, 100, 1600, 125])

    def test_partial_panels_cannot_assign_a_teammates_results_to_the_local_player(self):
        left_tag = {"text": "mate#4321", "bbox": [210, 100, 350, 125]}
        right_tag = {"text": "runner#0001", "bbox": [1400, 100, 1570, 125]}
        only_teammate = result_words(50, 300, 0.8, runner="9")
        cases = {
            "other account only": [*only_teammate, left_tag],
            "heading without a corresponding card": [*only_teammate, right_tag],
            "both headings but only teammate stats": [*only_teammate, left_tag, right_tag],
            "illegible heading": only_teammate,
            "tag in the stat body": [*only_teammate, {"text": "runner#0001", "bbox": [210, 710, 350, 738]}],
            "different punctuation": [*only_teammate, *result_words(930, 300, 0.8),
                                      {**left_tag, "text": "run_ner#0001"}],
            "matching suffix of a longer account": [*only_teammate, {**left_tag, "text": "runner#0001"},
                                                    {"text": "other", "bbox": [135, 100, 203, 125]}],
            "duplicate heading": [*only_teammate, {**left_tag, "text": "runner#0001"}, right_tag],
        }
        for case, words in cases.items():
            with self.subTest(case=case), patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words), \
                    patch.object(self.ocr, "read_loadout_tab") as loadout:
                report = self.ocr.read_report(self.image, player_gamertag="runner#0001")
                for field in ("survived", "runner_eliminations", "kills", "player_gamertag"):
                    self.assertIsNone(report.get(field))
                    self.assertEqual(report["field_evidence"][field]["method"], "unconfirmed_player_panel")
                loadout.assert_not_called()

    def test_split_tag_identifies_the_matching_column(self):
        words = [*result_words(50, 300, 0.8, runner="9"), *result_words(700, 300, 0.8, runner="2"),
                 {"text": "mate#4321", "bbox": [210, 100, 350, 125]},
                 {"text": "runner", "bbox": [850, 100, 915, 125]},
                 {"text": "#", "bbox": [918, 100, 931, 125]},
                 {"text": "8064", "bbox": [936, 100, 991, 125]}]
        result = self.read(words, player_gamertag="runner#0001")
        self.assertEqual(result["runner_eliminations"], 2)
        self.assertEqual(result["field_evidence"]["player_gamertag"]["bbox"], [850, 100, 991, 125])
        words.append({"text": "Hello", "bbox": [780, 100, 843, 125]})
        result = self.read(words, player_gamertag="Hello runner#0001")
        self.assertEqual(result["runner_eliminations"], 2)
        self.assertEqual(result["field_evidence"]["player_gamertag"]["bbox"], [780, 100, 991, 125])
        words.append({"text": ")", "bbox": [755, 103, 769, 138]})
        result = self.read(words, player_gamertag="Hello runner#0001")
        self.assertEqual(result["runner_eliminations"], 2)

    def test_standalone_outcome_requires_a_prominent_centered_headline(self):
        for box, expected in (([240, 366, 347, 380], None), ([780, 490, 1138, 539], False)):
            with self.subTest(box=box):
                result = self.read([{"text": "ELIMINATED", "bbox": box}], player_gamertag="runner#0001")
                self.assertIs(result["survived"], expected)

    def test_report_limits_weapons_and_progress_fields_to_the_identified_card(self):
        words = [*result_words(50, 300, .8, runner="9"), *result_words(700, 300, .8, runner="2"),
                 {"text": "mate#4321", "bbox": [210, 100, 350, 125]},
                 {"text": "runner#0001", "bbox": [850, 100, 990, 125]},
                 {"text": "Primary Weapon", "bbox": [50, 630, 290, 650]},
                 {"text": "FOREIGN RIFLE", "bbox": [360, 630, 510, 650]},
                 {"text": "Vault Value", "bbox": [50, 680, 290, 700]},
                 {"text": "9,500", "bbox": [360, 680, 435, 700]},
                 {"text": "Player Level", "bbox": [50, 730, 290, 750]},
                 {"text": "19", "bbox": [360, 730, 415, 750]},
                 {"text": "Secondary Weapon", "bbox": [700, 630, 930, 650]},
                 {"text": "LOCAL PISTOL", "bbox": [970, 630, 1115, 650]}]
        with patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words) as recognize:
            report = self.ocr.read_report(self.image, player_gamertag="runner#0001")
        recognize.assert_called_once()
        self.assertEqual(report["runner_eliminations"], 2)
        self.assertEqual(report["secondary_weapon"], "LOCAL PISTOL")
        for field in ("primary_weapon", "vault_value", "player_level"):
            self.assertIsNone(report.get(field))
            self.assertEqual(report["field_evidence"][field]["status"], "unknown")

    def test_profile_stat_aliases_locate_new_labels(self):
        self.ocr.stat_labels["runner_eliminations"] = ["Players Defeated"]
        words = result_words()
        for word in words:
            if word["text"] == "Runner Eliminations":
                word["text"] = "Players Defeated"
        self.assertEqual(self.read(words)["runner_eliminations"], 0)

    def test_separated_and_unicode_negative_coordinate_signs(self):
        self.assertEqual(self.ocr._parse_coordinates("251.992844 - 357.184479"),
                         [251.992844, -357.184479])
        self.assertEqual(self.ocr._parse_coordinates("251.992844 −357.184479"),
                         [251.992844, -357.184479])

    def test_invalid_seconds_are_unknown(self):
        self.assertIsNone(self.ocr._parse_duration("12:99"))
        self.assertEqual(self.ocr._parse_duration("05:30"), 330)

    def test_fallback_reads_formatted_clock_from_the_labelled_row(self):
        self.ocr.allow_heavy_ocr = False
        for line, expected in (("Run Time 12:11 ⓘ", 731), ("Run Time 1:12:11", None),
                               ("Teammate 12:11", None), ("Run Time 12:11x", None)):
            with self.subTest(line=line), patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                    patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", True), \
                    patch("app.alpha.ocr_pipeline.pytesseract.image_to_string", return_value=line):
                result = self.ocr._read_numeric_crop(self.image, [300, 100, 600, 150],
                                                      "duration_seconds", [180, 100, 600, 150])
                self.assertEqual(result[0], expected)

    def test_aligned_count_requires_one_complete_glyph_and_agreement(self):
        box = [10, 30, 80, 56]
        image = Image.new("L", (360, 100))
        with patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", True), \
                patch("app.alpha.ocr_pipeline.pytesseract.image_to_string") as recognize:
            self.assertIsNone(self.ocr._read_aligned_stat(image, box, 250, 300, "crew_revives"))
            image.paste(255, (251, 30, 260, 55))
            self.assertIsNone(self.ocr._read_aligned_stat(image, box, 250, 250, "crew_revives"))
            image.paste(0, (251, 30, 260, 55))
            image.paste(255, (232, 30, 238, 55))
            image.paste(255, (244, 30, 250, 55))
            self.assertIsNone(self.ocr._read_aligned_stat(image, box, 250, 300, "crew_revives"))
            recognize.assert_not_called()
            image.paste(0, (232, 30, 238, 55))
            recognize.side_effect = ["1", "7"]
            self.assertIsNone(self.ocr._read_aligned_stat(image, box, 250, 300, "crew_revives"))
            recognize.side_effect = ["1", "1"]
            self.assertEqual(self.ocr._read_aligned_stat(image, box, 250, 300, "crew_revives"),
                             (1, "1", [244, 30, 250, 55]))

    def test_two_row_reads_cannot_overrule_a_conflicting_isolated_glyph(self):
        with patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", True), \
                patch("app.alpha.ocr_pipeline.pytesseract.image_to_string", return_value="Crew Revives 4"):
            value, text, method, _ = self.ocr._read_numeric_crop(
                self.image, [300, 100, 600, 150], "crew_revives", [180, 100, 600, 150],
                single_digit_check=lambda: (1, "1", [545, 110, 568, 142]))
        self.assertIsNone(value)
        self.assertEqual(text, "Crew Revives 4 | 1")
        self.assertEqual(method, "ocr_value_crop_conflict")

    def test_partial_count_requires_one_complete_glyph_in_its_own_card(self):
        label = [10, 30, 80, 55]
        field = "combatant_eliminations"
        row = "Combatant Eliminations 7 | Combatant Eliminations ?"
        glyph = (210, 30, 225, 55)
        with patch("app.alpha.ocr_pipeline.pytesseract.image_to_string", return_value="7") as recognize:
            for marks in ([], [(305, 30, 320, 55)], [(294, 30, 310, 55)],
                          [(77, 30, 91, 55)], [glyph, (184, 30, 196, 55)],
                          [glyph, (190, 43, 200, 44)], [(210, 40, 225, 55)]):
                with self.subTest(marks=marks):
                    image = Image.new("L", (360, 100))
                    for mark in marks:
                        image.paste(255, mark)
                    self.assertIsNone(self.ocr._confirm_partial_count(image, label, 300, field, row))
            image = Image.new("L", (360, 100))
            image.paste(255, glyph)
            for mismatch in ("Combatant Eliminations 7 | Combatant Eliminations 1",
                             "Crew Revives 7 | ?", "Combatant Eliminations 17 | ?",
                             "Combatant Eliminations O | ?"):
                self.assertIsNone(self.ocr._confirm_partial_count(image, label, 300, field, mismatch))
            recognize.assert_not_called()
            self.assertEqual(self.ocr._confirm_partial_count(image, label, 300, field, row),
                             (7, row + " | glyph 7", list(glyph)))
            self.assertEqual(recognize.call_args.kwargs["config"], "--psm 10")
            for glyph_reading in ("1", "g", ""):
                recognize.return_value = glyph_reading
                self.assertIsNone(self.ocr._confirm_partial_count(image, label, 300, field, row))

    def test_aligned_clock_rejects_a_clipped_prefix_or_an_extra_symbol(self):
        box = [10, 20, 60, 45]
        image = Image.new("L", (300, 80), color=255)
        for left in (95, 140, 161):
            image.paste(0, (left, 22, left + 10, 43))
        for top in (28, 37):
            image.paste(0, (121, top, 127, top + 5))
        with patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", True), \
                patch("app.alpha.ocr_pipeline.pytesseract.image_to_string", return_value="4:00") as tess, \
                patch("app.alpha.ocr_pipeline._ocr_sync", return_value="4:00"):
            self.assertEqual(self.ocr._read_aligned_stat(image, box, 210, 240, "duration_seconds")[0], 240)
            tess.reset_mock()
            for extra in [(52, 22, 66, 43), (74, 31, 85, 34), (180, 27, 186, 32)]:
                altered = image.copy()
                altered.paste(0, extra)
                self.assertIsNone(self.ocr._read_aligned_stat(altered, box, 210, 240, "duration_seconds"))
            self.assertIsNone(self.ocr._read_aligned_stat(image, box, 210, 166, "duration_seconds"))
            tess.assert_not_called()

    def test_signed_inventory_loss_does_not_allow_negative_counts(self):
        words = result_words()
        for word in words:
            if word["text"] == "1,240":
                word["text"] = "-1,226"
        self.assertEqual(self.read(words)["loot_value_total"], -1226)
        self.assertIsNone(self.ocr._stat_value("-1", "runner_eliminations"))

    def test_duration_ignores_adjacent_clock_icon_and_normalizes_digit_confusion(self):
        words = result_words()
        for word in words:
            if word["text"] == "05:30":
                word["text"] = "24:i5"
        words.append({"text": "0", "bbox": [1370, 520, 1400, 545]})
        self.assertEqual(self.read(words)["duration_seconds"], 1455)

    def test_single_digit_preprocessing_disagreement_stays_unknown(self):
        with patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", True), \
                patch("app.alpha.ocr_pipeline.pytesseract.image_to_string",
                      side_effect=["Crew Revives 4", "Crew Revives 1"]), \
                patch("app.alpha.ocr_pipeline._get_easyocr") as easyocr:
            value, raw, method, confidence = self.ocr._read_numeric_crop(
                self.image, [1200, 300, 1300, 350], "crew_revives", context_bbox=[800, 300, 1300, 350])
        self.assertIsNone(value)
        self.assertEqual(method, "ocr_preprocessing_conflict")
        self.assertIn("Crew Revives 4", raw)
        self.assertIn("Crew Revives 1", raw)
        easyocr.assert_not_called()

    def test_low_and_stats_modes_keep_unreadable_values_without_heavy_ocr(self):
        for resource_mode, capture_mode, explicit in [
            ("low", "video", None), ("balanced", "stats", None), ("balanced", "video", False),
        ]:
            with self.subTest(resource_mode=resource_mode, capture_mode=capture_mode, explicit=explicit), \
                    patch("app.api.settings_api.get_config_value", side_effect=lambda key: {
                        "resource_mode": resource_mode, "capture_mode": capture_mode}.get(key)), \
                    patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                    patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", False), \
                    patch("app.alpha.ocr_pipeline.EASYOCR_AVAILABLE", True), \
                    patch("app.alpha.ocr_pipeline._get_easyocr") as easyocr:
                ocr = AlphaOCR(allow_heavy_ocr=explicit)
                value, _, _, _ = ocr._read_numeric_crop(self.image, [800, 300, 1000, 350], "crew_revives")
                self.assertIsNone(value)
                easyocr.assert_not_called()

    def test_balanced_video_retains_optional_heavy_ocr_fallback(self):
        with patch("app.api.settings_api.get_config_value", side_effect=lambda key: {
                "resource_mode": "balanced", "capture_mode": "video"}.get(key)), \
                patch("app.alpha.ocr_pipeline._ocr_sync", return_value=""), \
                patch("app.alpha.ocr_pipeline.TESSERACT_AVAILABLE", False), \
                patch("app.alpha.ocr_pipeline.EASYOCR_AVAILABLE", True), \
                patch("app.alpha.ocr_pipeline._get_easyocr") as easyocr:
            easyocr.return_value.readtext.return_value = [(None, "7", 0.99)]
            ocr = AlphaOCR()
            value, _, _, _ = ocr._read_numeric_crop(self.image, [800, 300, 1000, 350], "crew_revives")
        self.assertEqual(value, 7)
        easyocr.assert_called_once_with()

    @unittest.skipUnless(sys.platform == "win32", "Actual styled text requires Windows OCR")
    def test_manually_checked_real_marathon_result_screens(self):
        from app.alpha.ocr_pipeline import TESSERACT_AVAILABLE, WINOCR_AVAILABLE
        if not TESSERACT_AVAILABLE or not WINOCR_AVAILABLE:
            self.skipTest("The real stylized single-digit fixtures need Windows OCR and Tesseract")
        root = Path(__file__).resolve().parents[1] / "app" / "alpha" / "training_data" / "stats"
        loss = root / "run_20260322_112611"
        if not (loss / "stats_3.jpg").is_file():
            self.skipTest("Optional real replay fixture is unavailable")
        # The fixture JSON supplies identity only. Values were checked against image pixels.
        identity = json.loads((loss / "ground_truth.json").read_text(encoding="utf-8"))["player_gamertag"]
        cases = [
            (loss / "stats_3.jpg", {"survived": False, "combatant_eliminations": 0,
             "runner_eliminations": 0, "crew_revives": 0, "loot_value_total": -1226, "duration_seconds": 187}),
            (root / "run_20260322_130116" / "stats_2.jpg", {"survived": True,
             "combatant_eliminations": 15, "runner_eliminations": 1, "crew_revives": 1,
             "loot_value_total": 1833, "duration_seconds": 1455}),
            (root / "run_20260322_141028" / "stats_1.jpg", {"duration_seconds": 731}),
            (root / "run_20260322_141028" / "stats_3.jpg", {"survived": None}),
            (root / "run_20260322_155028" / "stats_1.jpg", {"survived": True, "combatant_eliminations": 9,
             "runner_eliminations": None, "crew_revives": None, "loot_value_total": None, "duration_seconds": 1173}),
            (root / "run_20260328_151054" / "stats_2.jpg", {"crew_revives": None}),
            (root / "run_20260328_171234" / "stats_3.jpg", {"combatant_eliminations": 8}),
        ]
        with patch("app.alpha.ocr_pipeline.EASYOCR_AVAILABLE", False):
            for path, expected in cases:
                with self.subTest(path=path.name), Image.open(path) as image:
                    result = self.ocr.read_stats_tab(image, player_gamertag=identity)
                    for field, value in expected.items():
                        self.assertEqual(result[field], value, field)


class ScreenshotMergeTests(unittest.TestCase):
    def processor(self):
        processor = AlphaProcessor.__new__(AlphaProcessor)
        processor.ocr = AlphaOCR()
        processor.profile = processor.ocr.profile
        return processor

    def test_template_engine_is_lazy_and_reused(self):
        with patch("app.alpha.processor.TemplateEngine") as factory:
            processor = AlphaProcessor()
            factory.assert_not_called()
            self.assertIs(processor.engine, factory.return_value)
            self.assertIs(processor.engine, factory.return_value)
            factory.assert_called_once_with()

    def test_deploy_and_stats_folder_uses_map_ocr_without_template_assets(self):
        with TemporaryDirectory() as directory:
            for filename in ("deploy.jpg", "stats_1.jpg"):
                Image.new("RGB", (1920, 1080)).save(Path(directory) / filename)
            with patch("app.api.settings_api.get_config_value", side_effect=lambda key: {
                    "resource_mode": "low", "capture_mode": "stats"}.get(key)), \
                    patch("app.alpha.processor.TemplateEngine") as templates, \
                    patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=result_words()), \
                    patch("app.alpha.ocr_pipeline._get_easyocr") as easyocr:
                processor = AlphaProcessor()
                processor.ocr.read_map_name = Mock(return_value={"map_name": "Perimeter",
                                                                 "_confidence": {"map_name": 0.85}})
                processor.ocr.read_spawn_coordinates = Mock(return_value={"spawn_coordinates": None})
                result = processor.process_phase1(directory)
                self.assertEqual(result["map_name"], "Perimeter")
                self.assertFalse(result["needs_review"])
                templates.assert_not_called()
                easyocr.assert_not_called()

    def test_conflicting_screenshots_abstain_and_agreement_can_resolve(self):
        for readings, expected in [([0, 7], None), ([0, 7, 7], 7)]:
            with self.subTest(readings=readings), TemporaryDirectory() as directory:
                for index in range(len(readings)):
                    Image.new("RGB", (20, 20), (index * 45, 0, 0)).save(Path(directory) / f"stats_{index}.jpg")
                processor = self.processor()

                def recognize(img, **kwargs):
                    index = int(Path(img.filename).stem.split("_")[-1])
                    value = readings[index]
                    return {"combatant_eliminations": value, "runner_eliminations": 0,
                            "_confidence": {"combatant_eliminations": 0.85, "runner_eliminations": 0.85},
                            "field_evidence": {"combatant_eliminations": field_evidence(
                                value, image_path=img.filename, method="winocr_label_anchor")}}

                processor.ocr.read_stats_tab = recognize
                result = processor._extract_stats(Path(directory))
                self.assertEqual(result.get("combatant_eliminations"), expected)
                self.assertEqual(result.get("kills"), expected)

    def test_stats_only_phase_one_exposes_incomplete_evidence(self):
        with TemporaryDirectory() as directory:
            processor = self.processor()
            processor._extract_loadout = Mock(return_value={})
            processor._extract_shell = Mock(return_value={})
            processor._extract_coordinates = Mock(return_value={})
            processor._extract_stats = Mock(return_value={"runner_eliminations": 0})
            result = processor.process_phase1(directory)
        self.assertTrue(result["needs_review"])
        self.assertEqual(result["game_id"], "marathon")
        self.assertEqual(result["profile_version"], processor.profile["version"])
        self.assertEqual(result["field_evidence"]["runner_eliminations"]["status"], "observed")
        self.assertEqual(result["field_evidence"]["survived"]["status"], "unknown")
        self.assertIsNone(processor.process_phase2(result)["grade"])

    def test_incomplete_shell_vocabulary_abstains_before_prediction(self):
        with TemporaryDirectory() as directory:
            Image.new("RGB", (20, 20)).save(Path(directory) / "character_crop.jpg")
            processor = self.processor()
            processor.shell_classifier = SimpleNamespace(class_names=["triage", "vandal"], predict=Mock())
            result = processor._extract_shell(Path(directory))
        self.assertIsNone(result["shell_name"])
        self.assertEqual(result["field_evidence"]["shell_name"]["method"], "classifier_vocab_incomplete")
        processor.shell_classifier.predict.assert_not_called()

    def test_extract_stats_uses_the_supplied_target_or_the_saved_setting(self):
        with TemporaryDirectory() as directory:
            Image.new("RGB", (20, 20)).save(Path(directory) / "stats_1.jpg")
            processor = self.processor()
            processor.ocr.read_stats_tab = Mock(return_value={})
            with patch("app.api.settings_api.get_config_value", return_value="saved#1234") as saved:
                processor._extract_stats(Path(directory))
                self.assertEqual(processor.ocr.read_stats_tab.call_args.kwargs["player_gamertag"], "saved#1234")
                saved.assert_called_once_with("player_gamertag")
            with patch("app.api.settings_api.get_config_value") as saved:
                processor._extract_stats(Path(directory), "readyup#5678")
                self.assertEqual(processor.ocr.read_stats_tab.call_args.kwargs["player_gamertag"], "readyup#5678")
                saved.assert_not_called()

    def test_configured_identity_survives_a_contradictory_readyup_read(self):
        local = {"text": "runner#0001", "bbox": [850, 100, 990, 125]}
        other = {"text": "teammate#4123", "bbox": [210, 100, 350, 125]}
        team = result_words(50, 300, 0.8, runner="9")
        confirmed = [*team, *result_words(700, 300, 0.8, runner="2"), other, local]
        with TemporaryDirectory() as directory:
            Image.new("RGB", (1920, 1080)).save(Path(directory) / "stats_1.jpg")
            for words, expected_count in ((confirmed, 2), ([*team, other], None)):
                processor = self.processor()
                readyup = field_evidence(other["text"], method="readyup_ocr", raw_text=other["text"])
                processor._extract_loadout = Mock(return_value={
                    "player_gamertag": other["text"], "_confidence": {"player_gamertag": .8},
                    "field_evidence": {"player_gamertag": readyup}})
                with self.subTest(count=expected_count), \
                        patch("app.api.settings_api.get_config_value", return_value="runner#0001"), \
                        patch("app.alpha.ocr_pipeline._ocr_layout_sync", return_value=words):
                    result = processor.process_phase1(directory)
                self.assertEqual(result["runner_eliminations"], expected_count)
                identity = result["field_evidence"]["player_gamertag"]
                self.assertIn(readyup, identity["observations"])
                if expected_count is None:
                    self.assertIsNone(result["player_gamertag"])
                    self.assertEqual(identity["status"], "conflict")
                else:
                    self.assertEqual(result["player_gamertag"], "runner#0001")
                    self.assertEqual(identity["bbox"], local["bbox"])


class HybridValidationTests(unittest.TestCase):
    def router(self):
        profile = AlphaOCR().profile
        result = {"survived": True, "kills": 7, "combatant_eliminations": 7,
                  "runner_eliminations": 0, "crew_revives": 1, "loot_value_total": 1240,
                  "duration_seconds": 330, "map_name": "Perimeter", "shell_name": "Triage",
                  "spawn_coordinates": [1.2, -3.4], "primary_weapon": "Weapon A",
                  "secondary_weapon": "Weapon B", "needs_review": False,
                  "_confidence": {field: 0.85 for field in CRITICAL_FIELDS},
                  "_low_confidence_fields": [], "field_evidence": {}}
        router = HybridRouter(mode="hybrid")
        router._alpha = SimpleNamespace(profile=profile, process_run=Mock(return_value=result))
        return router, result

    def test_missing_identity_field_is_routed_and_threshold_zero_is_preserved(self):
        router, result = self.router()
        result["map_name"] = None
        router._targeted_claude_call = Mock(return_value=None)
        router.process_run(".")
        self.assertIn("map_name", router._targeted_claude_call.call_args.args[1])
        self.assertEqual(HybridRouter(confidence_threshold=0).threshold, 0)

    def test_cloud_cannot_inject_fields_or_coerce_string_booleans(self):
        router, result = self.router()
        result["survived"] = None
        result["_low_confidence_fields"] = ["survived"]
        router._targeted_claude_call = Mock(return_value={"survived": "false", "game_id": "other"})
        output = router.process_run(".")
        self.assertIsNone(output["survived"])
        self.assertNotIn("game_id", output)
        self.assertIn("survived", output["_low_confidence_fields"])

    def test_cloud_zero_has_unverified_evidence_and_keeps_review_required(self):
        router, result = self.router()
        result["runner_eliminations"] = None
        result["_low_confidence_fields"] = ["runner_eliminations"]
        router._targeted_claude_call = Mock(return_value={"runner_eliminations": 0})
        output = router.process_run(".")
        self.assertEqual(output["runner_eliminations"], 0)
        self.assertTrue(output["needs_review"])
        evidence = output["field_evidence"]["runner_eliminations"]
        self.assertIsNone(evidence["confidence"])
        self.assertEqual(evidence["method"], "claude_unverified")

    def test_cloud_inventory_accepts_signed_loss_while_counts_remain_nonnegative(self):
        router, _ = self.router()
        self.assertEqual(router._validated_value("loot_value_total", -1226), -1226)
        self.assertIsNone(router._validated_value("runner_eliminations", -1))


class TemplateRegressionTests(unittest.TestCase):
    def test_color_gate_means_match_the_original_channel_and_overall_means(self):
        rng = np.random.default_rng(7)
        frame = rng.integers(0, 256, (83, 137, 3), dtype=np.uint8)
        region = (.1, .2, .88, .81)
        for image in (frame, frame[:, ::-1], frame.astype(np.float32)):
            h, w = image.shape[:2]
            crop = image[int(h*.2):int(h*.81), int(w*.1):int(w*.88)]
            self.assertEqual(TemplateEngine._region_color_stats(image, region), {
                "avg_b": float(crop[:, :, 0].mean()), "avg_g": float(crop[:, :, 1].mean()),
                "avg_r": float(crop[:, :, 2].mean()), "brightness": float(crop.mean()),
            })

    def test_only_matched_templates_are_decoded_and_cached(self):
        with TemporaryDirectory() as directory:
            maps = Path(directory) / "maps"
            maps.mkdir()
            for name in ("TEST_3840x2160", "MAP_4K_reference"):
                (maps / f"{name}.jpg").touch()
            image = np.random.default_rng(8).integers(0, 256, (9, 10, 3), dtype=np.uint8)
            with patch("app.alpha.templates.TEMPLATES_DIR", Path(directory)), \
                 patch("app.alpha.templates.cv2.imread", return_value=image) as decode:
                engine = TemplateEngine()
                decode.assert_not_called()
                template = engine._gray_template("maps/TEST_3840x2160")
                self.assertIs(template, engine._gray_template("maps/TEST_3840x2160"))
                np.testing.assert_array_equal(template, cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
                decode.assert_called_once_with(str(maps / "TEST_3840x2160.jpg"))

    def test_banner_fallback_retains_loaded_template_key(self):
        engine = TemplateEngine.__new__(TemplateEngine)
        engine._templates = {"banners/ELIMINATED_3840x2160": np.ones((20, 20), dtype=np.uint8)}
        engine._match_template = Mock(return_value=(True, 0.9, (1, 1)))
        self.assertFalse(engine.detect_survived(np.zeros((100, 200, 3), dtype=np.uint8)))
        self.assertEqual(engine._match_template.call_args.args[1], "banners/ELIMINATED_3840x2160")

    def test_reference_resolution_includes_half_scale_for_1080p(self):
        engine = TemplateEngine.__new__(TemplateEngine)
        template = np.random.default_rng(7).integers(0, 256, (60, 200), dtype=np.uint8)
        engine._templates = {"maps/TEST_3840x2160": template}
        frame = np.zeros((1080, 1920), dtype=np.uint8)
        frame[300:330, 500:600] = cv2.resize(template, (100, 30))
        matched, confidence, location = engine._match_template_multiscale(
            frame, "maps/TEST_3840x2160", threshold=0.9)
        self.assertTrue(matched)
        self.assertGreater(confidence, 0.9)
        self.assertEqual(location, (500, 300))

    def test_normal_backend_working_directory_imports_local_router(self):
        result = subprocess.run([sys.executable, "-c", "import app.alpha.hybrid_router"],
                                cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


class HighlightRegressionTests(unittest.TestCase):
    def test_new_notifications_within_five_seconds_remain_distinct(self):
        detector = HighlightDetector.__new__(HighlightDetector)
        events = [{"timestamp": 0, "state": "pvp_kill", "kill_feed": "RUNNER ELIM"},
                  {"timestamp": 1, "state": "pvp_kill", "kill_feed": "RUNNER ELIM"},
                  {"timestamp": 2, "state": "idle"},
                  {"timestamp": 3, "state": "pvp_kill", "kill_feed": "RUNNER ELIM"}]
        self.assertEqual(detector._find_events(events, "pvp_kill"), [0, 3])

    def test_persistent_notification_cannot_create_a_three_kill_streak(self):
        detector = HighlightDetector.__new__(HighlightDetector)
        events = [{"timestamp": index, "state": "pve_kill", "kill_feed": "COMBATANT ELIM"}
                  for index in range(3)]
        self.assertEqual(detector._find_pve_streaks(events), [])

    def test_overlap_includes_an_earlier_longer_clip(self):
        detector = HighlightDetector.__new__(HighlightDetector)
        clips = [{"type": "pvp_kill", "timestamp_seconds": 10, "duration_seconds": 5},
                 {"type": "combat", "timestamp_seconds": 0, "duration_seconds": 20}]
        self.assertEqual(len(detector._deduplicate(clips)), 1)

    def test_noncombat_audio_does_not_raise_kill_confidence(self):
        detector = HighlightDetector.__new__(HighlightDetector)
        segments = [SimpleNamespace(start_sec=0, end_sec=10, is_combat=False)]
        self.assertFalse(detector._audio_active_at(segments, 5))

    def test_sampling_rate_controls_timestamps(self):
        detector = HUDDetector.__new__(HUDDetector)
        detector._frame_batches = Mock(return_value=[
            (0, ["frame_1.jpg", "frame_2.jpg"]), (2, ["frame_3.jpg"]),
        ])
        detector.analyze_frame = Mock(side_effect=lambda path: {"state": "idle"})
        events = detector.scan_video("unused.mp4", fps=2)
        self.assertEqual([event["timestamp"] for event in events], [0, 0.5, 1.0])


if __name__ == "__main__":
    unittest.main()
