"""A repeated or damaged screenshot must not outvote independent evidence."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
from app.alpha.ocr_pipeline import field_evidence
from app.alpha.processor import AlphaProcessor


def observation(img, **kwargs):
    value = bool(img.getpixel((0, 0))[0])
    return {"survived": value, "_confidence": {"survived": 0.95}, "field_evidence": {
        "survived": field_evidence(value, method="label", image_path=img.filename, bbox=[0, 0, 10, 10])}}


class CaptureEvidenceFaultTests(TestCase):
    def test_duplicate_static_frame_cannot_break_a_tie_or_trigger_color_fallback(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            a = path / "stats_1.png"
            Image.new("RGB", (40, 25), "white").save(a)
            (path / "stats_3.png").write_bytes(a.read_bytes())
            Image.new("RGB", (40, 25), "black").save(path / "stats_2.png")
            Image.new("RGB", (40, 25), "red").save(path / "endgame.jpg")
            processor = AlphaProcessor(allow_heavy_ocr=False)
            with patch.object(processor.ocr, "read_report", side_effect=observation) as read, \
                    patch.object(processor.ocr, "read_stats_tab") as fallback:
                result = processor._extract_stats(path, "Local#1234")
            self.assertEqual(read.call_count, 2)
            fallback.assert_not_called()
            self.assertIsNone(result.get("survived"))
            conflict = result["field_evidence"]["survived"]
            self.assertEqual(conflict["status"], "conflict")
            self.assertEqual({item["value"] for item in conflict["observations"]}, {False, True})
            self.assertTrue(all(Path(item["image_path"]).is_file() for item in conflict["observations"]))

    def test_truncated_capture_does_not_hide_a_good_scorecard(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            for name in ("readyup.jpg", "deploy.jpg", "stats_2.jpg"):
                (path / name).write_bytes(b"truncated")
            Image.new("RGB", (40, 25), "black").save(path / "stats_1.png")
            processor = AlphaProcessor(allow_heavy_ocr=False)
            with patch.object(processor.ocr, "read_report", side_effect=observation):
                result = processor.process_phase1(path)
            self.assertIs(result["survived"], False)
            self.assertEqual(result["deaths"], 1)
            self.assertEqual(Path(result["field_evidence"]["survived"]["image_path"]).name, "stats_1.png")
            (path / "stats_1.png").unlink()
            with self.assertRaisesRegex(ValueError, "No result screenshot could be decoded"):
                processor._extract_stats(path)

    def test_endgame_requires_a_text_reading_and_retains_source(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            Image.new("RGB", (200, 100), "red").save(path / "endgame.jpg")
            processor = AlphaProcessor(allow_heavy_ocr=False)
            with patch("app.alpha.processor.TemplateEngine") as template, \
                    patch.object(processor.ocr, "read_stats_tab", return_value={"survived": None}) as read:
                self.assertIsNone(processor._extract_stats(path, "Local#1234").get("survived"))
                self.assertEqual(read.call_args.kwargs["player_gamertag"], "Local#1234")
                template.assert_not_called()
            processor.ocr.read_stats_tab = Mock(side_effect=observation)
            result = processor._extract_stats(path, "Local#1234")
            self.assertIs(result["survived"], True)
            self.assertEqual(result["field_evidence"]["survived"]["image_path"], str(path / "endgame.jpg"))
