"""Exercise actual Windows OCR and the screenshot pipeline in disposable storage."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


def run_pipeline_worker():
    """Run in a fresh process so imported application state cannot touch user data."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from io import BytesIO
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

    from app.config import _DATA_DIR
    from app.database import SessionLocal, engine
    from app.game_profiles import get_game_profile
    from app.main import app, initialize_database
    initialize_database()
    from app.models import Run
    from app.alpha.grading import calculate_grade
    from app.video_processor import process_stats_capture

    storage = Path(_DATA_DIR)
    assert storage.is_relative_to(Path(os.environ["APPDATA"]).resolve())
    folder = storage / "clips" / "run_20261115_120000"
    screenshots = folder / "screenshots"
    screenshots.mkdir(parents=True)
    font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 32)
    banner_font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 40)
    for index, left in enumerate((650, 850), 1):
        image = Image.new("RGB", (1920, 1080), (12, 12, 15))
        draw = ImageDraw.Draw(image)
        draw.text((left + 100, 170), "EXFILTRATED", font=banner_font, fill=(70, 220, 160))
        for row, (label, value) in enumerate([
            ("Combatant Eliminations", "7"), ("Runner Eliminations", "0"),
            ("Crew Revives", "2"), ("Inventory Value", "1,240"), ("Run Time", "05:30"),
        ]):
            draw.text((left, 300 + row * 65), label, font=font, fill="white")
            draw.text((left + 500, 300 + row * 65), value, font=font, fill="white")
        image.save(screenshots / f"stats_{index}.jpg", quality=95)

    deployment = Image.new("RGB", (1920, 1080), (12, 12, 15))
    ImageDraw.Draw(deployment).text((800, 470), "PERIMETER", font=banner_font, fill="white")
    deployment.save(screenshots / "deploy.jpg", quality=95)

    profile = get_game_profile()
    manifest = folder / "capture.json"
    manifest.write_text(json.dumps({
        "state": "complete", "game_id": "marathon", "profile_version": "older-capture-profile",
        "started_at": "2026-11-15T12:00:00+00:00", "completed_at": "2026-11-15T12:05:30+00:00",
        "capture_mode": "stats", "map_name": "Perimeter",
    }), encoding="utf-8")

    phases = []
    assert "torch" not in sys.modules
    assert "easyocr" not in sys.modules
    with patch("app.alpha.processor.TemplateEngine") as templates:
        processed = process_stats_capture(str(manifest), on_phase=phases.append)
        templates.assert_not_called()
    assert "torch" not in sys.modules
    assert "easyocr" not in sys.modules
    identifier = processed["run_id"]
    assert processed["status"] == "success"
    assert processed["clips"] == []
    assert phases == ["analyzing_stats", "saving"]
    expected = {"survived": True, "combatant_eliminations": 7, "runner_eliminations": 0,
                "crew_revives": 2, "loot_value_total": 1240, "duration_seconds": 330,
                "kills": 7, "deaths": 0, "capture_mode": "stats", "needs_review": False}
    with SessionLocal() as database:
        stored = database.get(Run, identifier)
        for field, value in expected.items():
            assert getattr(stored, field) == value, (field, getattr(stored, field), value)
        assert stored.capture_source == str(manifest.resolve())
        assert stored.profile_version == profile["version"]
        assert database.query(Run).count() == 1

    with patch("app.api.capture_api.ensure_engine_started"), \
            patch("app.api.capture_api.shutdown_engine"), TestClient(app) as client:
        response = client.get(f"/api/runs/{identifier}")
        assert response.status_code == 200, response.text
        payload = response.json()
        for field, value in expected.items():
            assert payload[field] == value, (field, payload[field], value)
        evidence = payload["field_evidence"]["runner_eliminations"]
        assert evidence["value"] == 0
        assert evidence["raw_text"] == "0"
        assert evidence["status"] == "observed"
        assert evidence["confidence"] is None
        assert evidence["bbox"]
        source_path = Path(evidence["image_path"])
        assert source_path.parent == screenshots
        source = client.get(f"/api/runs/{identifier}/evidence/runner_eliminations")
        assert source.status_code == 200, source.text
        assert source.headers["content-type"] == "image/jpeg"
        with Image.open(BytesIO(source.content)) as returned, Image.open(source_path) as original:
            expected_crop = original.convert("RGB").crop(tuple(evidence["bbox"]))
            assert returned.size == expected_crop.size
            difference = ImageChops.difference(returned.convert("RGB"), expected_crop)
            assert max(ImageStat.Stat(difference).mean) < 20

        corrected = client.put(f"/api/runs/{identifier}", json={"runner_eliminations": 6})
        assert corrected.status_code == 200, corrected.text
        corrected_payload = corrected.json()
        assert corrected_payload["runner_eliminations"] == 6
        assert corrected_payload["kills"] == 13
        assert corrected_payload["grade"] is None
        assert corrected_payload["summary"] is None
        assert corrected_payload["field_evidence"]["runner_eliminations"]["status"] == "corrected"
        assert corrected_payload["field_evidence"]["runner_eliminations"]["raw_text"] == "0"

        with patch("app.alpha.processor.TemplateEngine") as templates:
            repeated = process_stats_capture(str(manifest))
            templates.assert_not_called()
        assert "torch" not in sys.modules
        assert "easyocr" not in sys.modules
        assert repeated["run_id"] == identifier
        after = client.get(f"/api/runs/{identifier}").json()
        assert after["runner_eliminations"] == 6
        assert after["kills"] == 13
        assert after["field_overrides"]["runner_eliminations"] == 6
        assert after["field_evidence"]["runner_eliminations"]["status"] == "corrected"
        assert client.get("/api/runs/").json()["total"] == 1
        corrected_grade = calculate_grade(True, 6, 7, 1240, 2, 330)
        assert after["grade"] in (None, corrected_grade), (after["grade"], corrected_grade)
        evidence_after = client.get(f"/api/runs/{identifier}/evidence/runner_eliminations")
        assert evidence_after.status_code == 200

    engine.dispose()
    print("PIPELINE_CHECK " + json.dumps({"run_id": identifier, "explicit_zero": True,
          "idempotent": True, "corrections_preserved": True, "evidence_bytes": len(source.content)}))


@unittest.skipUnless(sys.platform == "win32" and importlib.util.find_spec("winocr"),
                     "Actual Windows OCR requires Windows and winocr")
class StatsPipelineIntegrationTests(unittest.TestCase):
    def test_screenshot_database_evidence_and_correction_round_trip(self):
        with TemporaryDirectory(prefix="runlog_stats_pipeline_") as directory:
            scratch = Path(directory).resolve()
            environment = os.environ.copy()
            environment.update({
                "APPDATA": str(scratch), "DATABASE_URL": "sqlite:///" + (scratch / "pipeline.db").as_posix(),
                "MEDIA_UPLOAD_DIR": str(scratch / "uploads"), "ANTHROPIC_API_KEY": "",
                "PYTHONDONTWRITEBYTECODE": "1",
            })
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker"],
                                    cwd=Path(__file__).resolve().parents[1], env=environment,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            marker = next(line for line in result.stdout.splitlines() if line.startswith("PIPELINE_CHECK "))
            report = json.loads(marker.removeprefix("PIPELINE_CHECK "))
            self.assertTrue(report["explicit_zero"])
            self.assertTrue(report["idempotent"])
            self.assertTrue(report["corrections_preserved"])
            self.assertGreater(report["evidence_bytes"], 0)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        run_pipeline_worker()
    else:
        unittest.main()
