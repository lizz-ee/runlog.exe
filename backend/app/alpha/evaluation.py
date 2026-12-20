"""Independent image labels, leakage-resistant splits, and extraction metrics.

Manifests contain schema_version=1, optional image_root, and a samples array.
Each sample supplies image, run_id, patch_id, labels, and provenance. Provenance
records kind, independent=true, reviewer, and reference. A reviewed image hash
can be pinned with sha256. Explicit split values preserve train/validation/test
assignments; images used for calibration belong in regression.
"""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import random


INDEPENDENT_SOURCES = {"human_review", "independent_visual_review", "game_telemetry"}


@dataclass(frozen=True)
class LabeledImage:
    image: Path
    run_id: str
    patch_id: str
    labels: dict
    provenance: dict
    player_gamertag: str | None = None
    screen_type: str = "stats"
    split: str | None = None
    sha256: str = ""


def load_labels(path: str | Path, *, independent_only: bool = True) -> list[LabeledImage]:
    """Load explicit per-image annotations; database exports cannot self-certify."""
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Label manifest needs schema_version 1 and a samples array")
    samples = data.get("samples")
    if not isinstance(samples, list):
        raise ValueError("Label manifest samples must be an array")
    if not isinstance(data.get("image_root", "."), str):
        raise ValueError("image_root must be a directory path")
    root = (path.parent / data.get("image_root", ".")).resolve()
    records = []
    run_patches = {}
    seen_images = set()
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("Each annotation must be an object")
        provenance = sample.get("provenance", {})
        if not isinstance(provenance, dict):
            raise ValueError("Annotation provenance must be an object")
        source = provenance.get("kind")
        independent = (source in INDEPENDENT_SOURCES and provenance.get("independent") is True
                       and isinstance(provenance.get("reviewer"), str) and bool(provenance["reviewer"].strip())
                       and isinstance(provenance.get("reference"), str) and bool(provenance["reference"].strip()))
        if independent_only and not independent:
            raise ValueError("Annotations need independent review or telemetry provenance; database/model labels are drafts")
        run_id, patch_id = sample.get("run_id"), sample.get("patch_id")
        if not isinstance(run_id, str) or not run_id.strip() or not isinstance(patch_id, str) or not patch_id.strip():
            raise ValueError("Each annotation needs explicit run_id and patch_id")
        if run_id in run_patches and run_patches[run_id] != patch_id:
            raise ValueError("One run cannot belong to multiple game patches")
        run_patches[run_id] = patch_id
        image_name = sample.get("image")
        if not isinstance(image_name, str):
            raise ValueError("Each annotation needs an image path")
        image = (root / image_name).resolve()
        if not image.is_relative_to(root) or not image.is_file():
            raise ValueError("Annotation images must exist inside image_root")
        if image in seen_images:
            raise ValueError("An image can appear only once in the label manifest")
        seen_images.add(image)
        labels = sample.get("labels")
        if not isinstance(labels, dict) or not labels:
            raise ValueError("Each image needs at least one explicitly annotated field")
        try:
            json.dumps(labels, allow_nan=False)
        except ValueError as error:
            raise ValueError("Annotation values must be finite") from error
        screen_type = sample.get("screen_type", "stats")
        if screen_type not in {"stats", "loadout", "readyup", "progress", "deploy"}:
            raise ValueError("Unsupported annotated screen_type")
        split = sample.get("split")
        if split not in {None, "train", "validation", "test", "regression"}:
            raise ValueError("Invalid annotation split")
        if split == "test" and sample.get("used_for_calibration") is True:
            raise ValueError("Calibration images belong in regression or training, not the held-out test set")
        if split is None and sample.get("used_for_calibration") is True:
            split = "regression"
        digest = hashlib.sha256(image.read_bytes()).hexdigest()
        if sample.get("sha256") and sample["sha256"] != digest:
            raise ValueError("Annotation image changed since it was reviewed")
        records.append(LabeledImage(image, run_id, patch_id, labels, dict(provenance),
                                    sample.get("player_gamertag"), screen_type, split, digest))
    return records


def grouped_split(records: list[LabeledImage], *, holdout_patch: str | None = None,
                  validation_fraction: float = 0.2, test_fraction: float = 0.2,
                  seed: int = 0) -> dict[str, list[LabeledImage]]:
    """Keep every crop from a run together and optionally reserve an entire patch."""
    if not 0 <= validation_fraction < 1 or not 0 <= test_fraction < 1:
        raise ValueError("Holdout fractions must be between zero and one")
    if validation_fraction + test_fraction >= 1:
        raise ValueError("Holdout fractions must leave training examples")
    groups = {}
    for record in records:
        groups.setdefault(record.run_id, []).append(record)
    keys = sorted(groups)
    random.Random(seed).shuffle(keys)
    assignments = {}
    for key, images in groups.items():
        if len({image.patch_id for image in images}) != 1:
            raise ValueError("One run cannot belong to multiple game patches")
        declared = {"train" if image.split == "regression" else image.split for image in images if image.split is not None}
        if len(declared) > 1:
            raise ValueError("Crops from one run cannot have conflicting dataset splits")
        if declared:
            assignments[key] = declared.pop()
    class_counts = Counter()
    group_classes = {}
    for key, images in groups.items():
        group_classes[key] = {str(image.labels["shell_name"]).casefold() for image in images
                              if image.labels.get("shell_name") is not None}
        class_counts.update(group_classes[key])
    if holdout_patch is not None:
        held_out = [key for key in keys if groups[key][0].patch_id == holdout_patch]
        if not held_out:
            raise ValueError("The requested held-out patch has no annotated examples")
        for key in held_out:
            if assignments.get(key) not in (None, "test"):
                raise ValueError("Held-out patch conflicts with an explicit training/validation assignment")
            assignments[key] = "test"
    for key, split in assignments.items():
        if split in {"validation", "test"}:
            class_counts.subtract(group_classes[key])
    if any(count < 1 for count in class_counts.values()):
        raise ValueError("The held-out data leaves a class without independent training examples")

    def select(candidates, count):
        selected = []
        for key in candidates:
            if len(selected) >= count:
                break
            if any(class_counts[name] <= 1 for name in group_classes[key]):
                continue
            selected.append(key)
            class_counts.subtract(group_classes[key])
        return selected

    test_keys = [key for key in keys if assignments.get(key) == "test"]
    validation_keys = [key for key in keys if assignments.get(key) == "validation"]
    pool = [key for key in keys if key not in assignments]
    if holdout_patch is None:
        test_keys += select(pool, max(0, math.ceil(len(keys) * test_fraction) - len(test_keys)))
    remaining = [key for key in pool if key not in test_keys]
    validation_keys += select(remaining, max(0, math.ceil(len(keys) * validation_fraction) - len(validation_keys)))
    train_keys = [key for key in keys if key not in test_keys and key not in validation_keys]
    splits = {"train": [image for key in train_keys for image in groups[key]],
              "validation": [image for key in validation_keys for image in groups[key]],
              "test": [image for key in test_keys for image in groups[key]]}
    seen = {}
    for split, images in splits.items():
        for image in images:
            if image.sha256 and image.sha256 in seen and seen[image.sha256] != split:
                raise ValueError("Duplicate image content crosses the dataset split")
            seen[image.sha256] = split
    return splits


def _same_value(actual, expected) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return actual == expected


def score_predictions(examples: list[tuple[LabeledImage, dict]]) -> dict:
    """Report exact reads, abstentions and wrong accepted values without tolerance."""
    counts = {"labeled": 0, "readable": 0, "accepted": 0, "accepted_readable": 0,
              "correct": 0, "wrong_accepts": 0, "abstentions": 0,
              "unreadable": 0, "correct_abstentions": 0, "false_accepts_on_unreadable": 0}
    fields = {}
    for record, prediction in examples:
        for field, expected in record.labels.items():
            field_counts = fields.setdefault(field, dict.fromkeys(counts, 0))
            actual = prediction.get(field)
            status = (prediction.get("field_evidence") or {}).get(field, {}).get("status")
            accepted = actual is not None and status not in {"unknown", "unsupported", "uncertain", "conflict"}
            additions = {"labeled": 1, "accepted": int(accepted)}
            if expected is None:
                additions.update(unreadable=1, correct_abstentions=int(not accepted),
                                 false_accepts_on_unreadable=int(accepted), wrong_accepts=int(accepted))
            else:
                correct = accepted and _same_value(actual, expected)
                additions.update(readable=1, accepted_readable=int(accepted), correct=int(correct),
                                 wrong_accepts=int(accepted and not correct), abstentions=int(not accepted))
            for key, value in additions.items():
                counts[key] += value
                field_counts[key] += value

    def rates(values):
        def divide(numerator, denominator):
            return numerator / denominator if denominator else None
        return {**values, "exact_accuracy": divide(values["correct"], values["readable"]),
                "coverage": divide(values["accepted_readable"], values["readable"]),
                "accepted_precision": divide(values["correct"], values["accepted"]),
                "false_accept_rate": divide(values["wrong_accepts"], values["accepted"])}

    return {"overall": rates(counts), "fields": {field: rates(value) for field, value in fields.items()},
            "provenance": dict(Counter(record.provenance.get("kind", "unknown") for record, _ in examples))}
