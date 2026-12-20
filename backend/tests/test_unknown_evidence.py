"""Unknown OCR observations retain source provenance through Phase 1 and storage."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.alpha.ocr_pipeline import field_evidence, merge_reads
from app.alpha.processor import AlphaProcessor
from app.database import Base
from app.models import Run, Session
from app.video_processor import save_run_to_db


class UnknownEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.screenshots = self.root / "screenshots"
        self.screenshots.mkdir()
        self.database = create_engine("sqlite://")
        self.addCleanup(self.database.dispose)
        Base.metadata.create_all(self.database)
        self.sessions = sessionmaker(bind=self.database)
        with self.sessions() as db:
            session = Session()
            db.add(session)
            db.commit()
            self.session_id = session.id
        database_patch = patch("app.database.SessionLocal", self.sessions)
        database_patch.start()
        self.addCleanup(database_patch.stop)

    def source(self, name="stats_1.jpg"):
        path = self.screenshots / name
        Image.new("RGB", (160, 90), (len(list(self.screenshots.iterdir())) * 30, 0, 0)).save(path)
        return path

    def phase_one(self, reports):
        processor = AlphaProcessor(allow_heavy_ocr=False)

        def read_report(image, **_kwargs):
            return deepcopy(reports[Path(image.filename).name])

        with patch.object(processor, "_extract_loadout", return_value={}), \
             patch.object(processor, "_extract_shell", return_value={}), \
             patch.object(processor, "_extract_coordinates", return_value={}), \
             patch.object(processor.ocr, "read_report", side_effect=read_report), \
             patch("app.api.settings_api.get_config_value", return_value=None):
            return processor.process_phase1(self.screenshots)

    def assert_saved_source(self, analysis, expected):
        analysis["_session_id"] = self.session_id
        identifier = save_run_to_db(analysis, capture_source=str(self.root / "capture.stats.json"))
        self.assertIsNotNone(identifier)
        with self.sessions() as db:
            run = db.get(Run, identifier)
            self.assertEqual(run.crew_revives, analysis["crew_revives"])
            self.assertEqual(run.field_evidence["crew_revives"], expected)

    def test_unknown_field_omitted_by_merge_reads_retains_its_failed_observation(self):
        image = self.source()
        source = field_evidence(
            method="ocr_preprocessing_conflict", raw_text="Crew Revives 0 | Crew Revives 8",
            image_path=str(image), bbox=[80, 30, 120, 45], status="conflict",
        )
        source["reason"] = "The two preprocessing passes disagree"
        report = merge_reads({"crew_revives": None, "field_evidence": {"crew_revives": source}})
        self.assertNotIn("crew_revives", report)

        analysis = self.phase_one({image.name: report})

        self.assertIsNone(analysis["crew_revives"])
        self.assertEqual(analysis["field_evidence"]["crew_revives"], source)
        self.assertTrue(analysis["needs_review"])
        self.assert_saved_source(analysis, source)

    def test_older_unknown_observation_cannot_overwrite_newer_accepted_source(self):
        older = self.source("stats_1.jpg")
        newer = self.source("stats_2.jpg")
        old_source = field_evidence(method="unreadable_digit", raw_text="Crew Revives ?",
                                    image_path=str(older), bbox=[70, 25, 125, 50])
        accepted = field_evidence(0, method="winocr_label_anchor", raw_text="0",
                                  image_path=str(newer), bbox=[100, 30, 115, 45])
        reports = {
            older.name: merge_reads({"crew_revives": None, "field_evidence": {"crew_revives": old_source}}),
            newer.name: merge_reads({"crew_revives": 0, "field_evidence": {"crew_revives": accepted}}),
        }

        analysis = self.phase_one(reports)

        self.assertEqual(analysis["crew_revives"], 0)
        self.assertEqual(analysis["field_evidence"]["crew_revives"], accepted)
        self.assert_saved_source(analysis, accepted)

    def test_conflicting_zero_and_eight_retain_both_reader_sources_through_phase_one_storage(self):
        image = self.source()
        zero = field_evidence(0, method="native_reader", raw_text="Crew Revives 0",
                              image_path=str(image), bbox=[80, 30, 120, 45])
        zero["reason"] = "Native scale observation"
        eight = field_evidence(8, method="alternate_reader", raw_text="Crew Revives 8",
                               image_path=str(image), bbox=[82, 31, 121, 46])
        eight["reason"] = "Alternate preprocessing observation"
        original_sources = deepcopy([zero, eight])
        report = merge_reads(
            {"crew_revives": 0, "field_evidence": {"crew_revives": zero}},
            {"crew_revives": 8, "field_evidence": {"crew_revives": eight}},
        )
        self.assertIsNone(report["crew_revives"])
        expected = deepcopy(report["field_evidence"]["crew_revives"])
        self.assertEqual(expected["method"], "conflicting_readers")
        self.assertEqual(expected["status"], "conflict")
        self.assertEqual(expected["observations"], original_sources)
        zero["bbox"][0] = 999
        eight["raw_text"] = "Changed after merge"

        analysis = self.phase_one({image.name: report})

        self.assertIsNone(analysis["crew_revives"])
        self.assertEqual(analysis["field_evidence"]["crew_revives"], expected)
        self.assertTrue(analysis["needs_review"])
        self.assert_saved_source(analysis, expected)

    def test_conflict_observations_are_bounded_deduplicated_and_do_not_reference_inputs(self):
        readings = []
        for index in range(12):
            value = 0 if index % 2 == 0 else 8
            source = field_evidence(value, method=f"reader_{index}", raw_text=str(value),
                                    bbox=[index, 0, index + 1, 1])
            reading = {"crew_revives": value, "field_evidence": {"crew_revives": source}}
            readings.extend([reading, deepcopy(reading)])
        merged = merge_reads(*readings)
        source = merged["field_evidence"]["crew_revives"]
        self.assertIsNone(merged["crew_revives"])
        self.assertEqual(len(source["observations"]), 8)
        self.assertEqual(len({json.dumps(item, sort_keys=True) for item in source["observations"]}), 8)
        carried = merge_reads(merged)
        json.dumps(carried, allow_nan=False)
        carried["field_evidence"]["crew_revives"]["observations"][0]["bbox"][0] = 999
        self.assertEqual(source["observations"][0]["bbox"][0], 0)
        self.assertEqual(readings[0]["field_evidence"]["crew_revives"]["bbox"][0], 0)


if __name__ == "__main__":
    unittest.main()
