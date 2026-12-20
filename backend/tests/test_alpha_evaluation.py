"""Independent annotation and held-out evaluation regressions without model training."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from app.alpha.evaluation import LabeledImage, grouped_split, load_labels, score_predictions
from app.alpha import data_prep
from app.alpha.data_prep import match_folder_to_run, write_label_draft
from app.alpha.train_shell_classifier import train
from app.alpha.validate import validate_all


class LabelManifestTests(unittest.TestCase):
    def manifest(self, directory, *, kind="human_review"):
        root = Path(directory)
        samples = []
        for index in range(8):
            name = f"image_{index}.png"
            Image.new("RGB", (8, 8), (index * 20, 10, 0)).save(root / name)
            samples.append({"image": name, "run_id": f"run-{index}", "patch_id": "patch-1",
                            "labels": {"shell_name": "Triage"}, "provenance": {
                                "kind": kind, "independent": True,
                                "reviewer": "test annotator", "reference": name}})
        path = root / "labels.json"
        path.write_text(json.dumps({"schema_version": 1, "samples": samples}), encoding="utf-8")
        return path

    def test_database_and_model_labels_cannot_self_certify(self):
        with TemporaryDirectory() as directory:
            for kind in ("database", "model"):
                path = self.manifest(directory, kind=kind)
                with self.assertRaisesRegex(ValueError, "independent"):
                    load_labels(path)

    def test_changed_images_and_calibration_test_leakage_are_rejected(self):
        with TemporaryDirectory() as directory:
            path = self.manifest(directory)
            data = json.loads(path.read_text())
            data["samples"][0]["sha256"] = "old-image-hash"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "changed"):
                load_labels(path)
            data["samples"][0].pop("sha256")
            data["samples"][0]["used_for_calibration"] = True
            data["samples"][0]["split"] = "test"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "Calibration"):
                load_labels(path)

    def test_training_dry_run_uses_independent_runs_without_loading_torch(self):
        with TemporaryDirectory() as directory:
            path = self.manifest(directory)
            report = train(path, dry_run=True)
            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["classes"], ["triage"])
            groups = [set(report["splits"][name]["runs"]) for name in ("train", "validation", "test")]
            self.assertFalse(groups[0] & groups[1] or groups[0] & groups[2] or groups[1] & groups[2])
            code = "import sys; from app.alpha.train_shell_classifier import train; train(sys.argv[1],dry_run=True); print('torch' in sys.modules)"
            process = subprocess.run([sys.executable, "-c", code, str(path)],
                                     cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(process.stdout.strip(), "False")

    def test_evaluation_uses_exact_manifest_values_and_reports_patch_metrics(self):
        with TemporaryDirectory() as directory:
            path = self.manifest(directory)
            report = validate_all(path, predictor=lambda record: {"shell_name": "Triage"})
            self.assertEqual(report["overall"]["exact_accuracy"], 1)
            self.assertEqual(report["overall"]["coverage"], 1)
            self.assertEqual(report["by_patch"]["patch-1"]["overall"]["correct"], 8)
            self.assertEqual(report["provenance"], {"human_review": 8})

    def test_empty_validation_has_no_fabricated_accuracy(self):
        report = validate_all()
        self.assertEqual(report["status"], "needs_labels")
        self.assertNotIn("accuracy", report)
        self.assertIsNone(score_predictions([])["overall"]["exact_accuracy"])


class GroupedHoldoutTests(unittest.TestCase):
    def records(self):
        records = []
        for name in ("triage", "vandal"):
            for run in range(5):
                for crop in range(2):
                    key = f"{name}-{run}-{crop}"
                    records.append(LabeledImage(Path(key), f"{name}-{run}", "new" if run == 4 else "old",
                        {"shell_name": name}, {"kind": "human_review"},
                        sha256=hashlib.sha256(key.encode()).hexdigest()))
        return records

    def test_entire_patch_and_all_run_crops_stay_out_of_training(self):
        splits = grouped_split(self.records(), holdout_patch="new", seed=7)
        self.assertEqual({image.patch_id for image in splits["test"]}, {"new"})
        self.assertTrue(all(image.patch_id == "old" for image in splits["train"]))
        sets = [{image.run_id for image in splits[name]} for name in ("train", "validation", "test")]
        self.assertFalse(sets[0] & sets[1] or sets[0] & sets[2] or sets[1] & sets[2])
        for split in splits.values():
            for run_id in {image.run_id for image in split}:
                self.assertEqual(sum(image.run_id == run_id for image in split), 2)

    def test_duplicate_content_cannot_leak_between_splits(self):
        records = self.records()
        records = [replace(record, sha256="duplicate") for record in records]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            grouped_split(records, holdout_patch="new")

    def test_declared_test_and_regression_runs_keep_their_roles(self):
        records = self.records()
        records = [replace(record, split="test" if record.run_id == "triage-4"
                           else "regression" if record.run_id == "vandal-0" else None)
                   for record in records]
        splits = grouped_split(records, seed=1)
        self.assertTrue(all(record.split != "test" for record in splits["train"]))
        self.assertTrue(all(record.split != "regression" for record in splits["test"]))
        self.assertEqual(sum(record.run_id == "triage-4" for record in splits["test"]), 2)
        self.assertEqual(sum(record.run_id == "vandal-0" for record in splits["train"]), 2)

    def test_run_crops_cannot_be_manually_assigned_across_training_and_test(self):
        records = self.records()
        records[0] = replace(records[0], split="train")
        records[1] = replace(records[1], split="test")
        with self.assertRaisesRegex(ValueError, "conflicting"):
            grouped_split(records)


class ExactMetricTests(unittest.TestCase):
    def test_wrong_accepts_and_abstentions_remain_separate(self):
        pairs = []
        for index, (expected, actual) in enumerate([(0, 0), (1, None), (None, 2), (2, 7)]):
            record = LabeledImage(Path(str(index)), str(index), "patch", {"runner_eliminations": expected}, {})
            pairs.append((record, {"runner_eliminations": actual}))
        result = score_predictions(pairs)["overall"]
        self.assertEqual(result["correct"], 1)
        self.assertEqual(result["abstentions"], 1)
        self.assertEqual(result["wrong_accepts"], 2)
        self.assertEqual(result["false_accepts_on_unreadable"], 1)
        self.assertAlmostEqual(result["exact_accuracy"], 1 / 3)
        self.assertAlmostEqual(result["coverage"], 2 / 3)
        self.assertAlmostEqual(result["accepted_precision"], 1 / 3)

    def test_boolean_zero_and_string_numbers_are_not_equal_labels(self):
        record = LabeledImage(Path("x"), "run", "patch", {"survived": False, "kills": 7}, {})
        result = score_predictions([(record, {"survived": 0, "kills": "7"})])["overall"]
        self.assertEqual(result["correct"], 0)
        self.assertEqual(result["wrong_accepts"], 2)


class DraftProvenanceTests(unittest.TestCase):
    def test_shell_crops_follow_profile_and_count_each_new_file_once(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            clips = root / "clips"
            run = {"id": 1, "date": "2026-11-18 10:01:03", "shell_name": "BISHOP"}
            screenshots = clips / "run_20261118_100103" / "screenshots"
            screenshots.mkdir(parents=True)
            for name in ("face_crop.jpg", "character_crop.jpg"):
                Image.new("RGB", (24, 24)).save(screenshots / name)
            with patch.object(data_prep, "TRAINING_DIR", root / "training"), patch.object(data_prep, "CLIPS_DIR", clips):
                counts = data_prep.extract_shells([run])
                self.assertEqual(counts["bishop"], 2)
                self.assertEqual(data_prep.extract_shells([run])["bishop"], 0)
            draft = json.loads((root / "training" / "shells" / "labels.draft.json").read_text())
            self.assertEqual(len(draft["samples"]), 2)
            self.assertTrue(all(s["labels"] == {"shell_name": "bishop"} for s in draft["samples"]))

    def test_nearest_match_is_unique_and_exact_duplicates_abstain(self):
        records = [{"id": 1, "date": "2026-03-22 11:27:00"},
                   {"id": 2, "date": "2026-03-22 11:26:12"}]
        self.assertEqual(match_folder_to_run("run_20260322_112611", records)["id"], 2)
        tied = [{"id": 1, "date": "2026-03-22 11:26:10"}, {"id": 2, "date": "2026-03-22 11:26:12"}]
        self.assertIsNone(match_folder_to_run("run_20260322_112611", tied))
        self.assertIsNone(match_folder_to_run("run_20260322_112611", [
            {"id": 1, "date": "2026-03-22 11:26:11"}, {"id": 2, "date": "2026-03-22 11:26:11"}]))

    def test_regenerating_database_draft_preserves_independent_annotations(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "labels.json"
            original = {"labels": {"loot_value_total": 1833}, "provenance": {"independent": True}}
            path.write_text(json.dumps(original))
            self.assertFalse(write_label_draft(path, {"labels": {"loot_value_total": 1633}}))
            self.assertEqual(json.loads(path.read_text()), original)


if __name__ == "__main__":
    unittest.main()
