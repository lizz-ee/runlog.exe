"""Replay independently reviewed image labels and report exact extraction metrics.

Run ``python -m app.alpha.validate --labels labels.json --split test`` from backend.
Database-generated ground_truth.json files remain unverified drafts.
"""

import argparse
import json
from pathlib import Path
import time

from PIL import Image

from .evaluation import load_labels, score_predictions


def validate_all(labels_path=None, *, split="test", limit=None, predictor=None):
    """Evaluate per-image annotations without reading or modifying the application DB."""
    if labels_path is None:
        return {"status": "needs_labels", "message":
                "Provide --labels with independently reviewed per-image annotations. "
                "Existing database exports do not establish detection accuracy."}
    records = [record for record in load_labels(labels_path)
               if record.split == split or (split == "test" and record.split is None)]
    if limit is not None:
        if limit < 1:
            raise ValueError("Replay limit must be positive")
        records = records[:limit]
    if predictor is None:
        from .ocr_pipeline import AlphaOCR, merge_reads
        ocr = AlphaOCR(allow_heavy_ocr=False)

        def predictor(record):
            with Image.open(record.image) as image:
                if record.screen_type in {"stats", "loadout", "progress"}:
                    return ocr.read_report(image, player_gamertag=record.player_gamertag)
                if record.screen_type == "readyup":
                    return merge_reads(ocr.read_readyup(image), ocr.read_shell_name(image))
                if record.screen_type == "deploy":
                    return merge_reads(ocr.read_map_name(image), ocr.read_spawn_coordinates(image))

    examples = []
    elapsed = []
    for record in records:
        started = time.perf_counter()
        prediction = predictor(record)
        elapsed.append(time.perf_counter() - started)
        examples.append((record, prediction))
    report = score_predictions(examples)
    patches = sorted({record.patch_id for record in records})
    report.update(status="complete", split=split, images=len(records), runs=len({record.run_id for record in records}),
                  assignment="unassigned_replay" if any(record.split is None for record in records) else "declared_split",
                  patches=patches, timing={"total_seconds": sum(elapsed),
                  "mean_seconds_per_image": sum(elapsed) / len(elapsed) if elapsed else None})
    report["by_patch"] = {patch: score_predictions([(record, result) for record, result in examples
                                                   if record.patch_id == patch]) for patch in patches}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, help="Version-1 per-image label manifest")
    parser.add_argument("--split", choices=("train", "validation", "test", "regression"), default="test")
    parser.add_argument("--limit", type=int, help="Maximum number of images to replay")
    parser.add_argument("--output", type=Path, help="Optional JSON result file")
    args = parser.parse_args()
    report = validate_all(args.labels, split=args.split, limit=args.limit)
    encoded = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
