"""
Alpha Processor — Orchestrator replacing Claude API calls for stat extraction.

This is the main entry point for the alpha pipeline. It provides the same
interface as video_processor.py's Claude calls but uses local detection:
  - Template matching for game state detection
  - winocr for text extraction
  - Pixel analysis for single-digit values
  - Rule-based grading
  - Template-based summaries

Usage:
    from .processor import AlphaProcessor
    proc = AlphaProcessor()

    # Phase 1: Extract stats from screenshots
    stats = proc.process_phase1(screenshots_dir)

    # Phase 2: Grade + summary (no video analysis)
    phase2 = proc.process_phase2(stats)
"""

import hashlib
import json
import logging
import sys
from pathlib import Path
from contextlib import closing

import cv2
import numpy as np
from PIL import Image

from ..phase1_control import checkpoint
from .grading import calculate_grade, generate_summary
from .ocr_pipeline import AlphaOCR, field_evidence, scorecard_reader
from .templates import TemplateEngine

logger = logging.getLogger(__name__)

# Default confidence threshold for hybrid fallback
DEFAULT_CONFIDENCE_THRESHOLD = 0.8


def _open_capture_image(path: Path, seen: set[bytes] | None = None) -> Image.Image | None:
    """Decode an individual capture and preserve its filename for review."""
    checkpoint()
    try:
        with path.open("rb") as stream:
            if seen is not None:
                fingerprint = hashlib.file_digest(stream, "sha256").digest()
                if fingerprint in seen:
                    return None
                stream.seek(0)
            image = Image.open(stream)
            try:
                image.load()
            except BaseException:
                image.close()
                raise
            image.filename = str(path)
            if seen is not None:
                seen.add(fingerprint)
            return image
    except (OSError, Image.DecompressionBombError) as exc:
        logger.warning("Skipping unreadable screenshot %s: %s", path.name, exc)
        return None


def _merge_field_evidence(target, incoming):
    """A later unreadable screenshot cannot erase an earlier observed source."""
    for field, source in incoming.items():
        if source.get("value") is not None or field not in target:
            target[field] = source


def _configured_player_tag():
    try:
        from ..api.settings_api import get_config_value
        tag = get_config_value("player_gamertag")
        if isinstance(tag, str):
            return tag.strip() or None
        return None
    except Exception:
        logger.debug("Saved player identity unavailable", exc_info=True)
        return None


class AlphaProcessor:
    """
    Local stat extraction processor — replaces all Claude API calls.

    Drop-in replacement for the Claude-based video_processor pipeline.
    Uses template matching + OCR + rule-based grading.
    """

    def __init__(self, game_id: str = "marathon", allow_heavy_ocr: bool | None = None):
        self._engine = None
        self.ocr = AlphaOCR(game_id=game_id, allow_heavy_ocr=allow_heavy_ocr)
        self.profile = self.ocr.profile
        self.shell_classifier = None
        logger.info("AlphaProcessor initialized (Claude-free mode)")

    @property
    def engine(self):
        """Load template assets only when an image actually needs template matching."""
        if self._engine is None:
            checkpoint()
            self._engine = TemplateEngine()
        return self._engine

    @engine.setter
    def engine(self, value):
        self._engine = value

    # =========================================================================
    # Phase 1: Stat Extraction (replaces Claude Calls 1A, 2A, 3A, 2)
    # =========================================================================

    def process_phase1(self, screenshots_dir: str | Path) -> dict:
        """
        Process all screenshots from a run and extract stats.

        Replaces:
          - Call 1A (loadout & identity): map, gamertag, squad, crew size, loadout value
          - Call 2A (shell ID): shell_name (requires trained classifier, returns None for now)
          - Call 3A (spawn coords): spawn_coordinates
          - Call 2 (end stats): survived, kills, loot, weapons, killed_by, etc.

        Parameters
        ----------
        screenshots_dir : path to folder containing run screenshots
            Expected files: readyup.jpg, deploy*.jpg, stats_*.jpg, endgame.jpg, etc.

        Returns
        -------
        dict with all extracted fields (same schema as video_processor output).
        Includes "_confidence" dict mapping field names to 0.0-1.0 scores,
        and "_low_confidence_fields" list of fields below threshold.
        """
        ss_dir = Path(screenshots_dir)
        result = {
            # Call 1A fields
            "map_name": None,
            "is_ranked": None,
            "player_gamertag": None,
            "squad_members": None,
            "crew_size": None,
            "loadout_value": None,
            # Call 2A fields
            "shell_name": None,
            # Call 3A fields
            "spawn_coordinates": None,
            # Call 2 fields
            "survived": None,
            "kills": None,
            "combatant_eliminations": None,
            "runner_eliminations": None,
            "deaths": None,
            "crew_revives": None,
            "duration_seconds": None,
            "loot_value_total": None,
            "primary_weapon": None,
            "secondary_weapon": None,
            "killed_by": None,
            "killed_by_weapon": None,
            "killed_by_damage": None,
            "damage_contributors": None,
            "player_level": None,
            "vault_value": None,
            "stats_tab_found": False,
            "loadout_tab_found": False,
        }
        confidence = {}
        evidence = {}

        # --- Call 1A: Loadout & Identity (deploy + readyup screenshots) ---
        loadout_data = self._extract_loadout(ss_dir)
        conf = loadout_data.pop("_confidence", {})
        _merge_field_evidence(evidence, loadout_data.pop("field_evidence", {}))
        result.update(loadout_data)
        confidence.update(conf)

        # --- Call 2A: Shell ID (character crop from readyup screenshots) ---
        shell_data = self._extract_shell(ss_dir)
        conf = shell_data.pop("_confidence", {})
        _merge_field_evidence(evidence, shell_data.pop("field_evidence", {}))
        result.update(shell_data)
        confidence.update(conf)

        # --- Call 3A: Spawn Coordinates (deploy screenshots) ---
        coords_data = self._extract_coordinates(ss_dir)
        conf = coords_data.pop("_confidence", {})
        _merge_field_evidence(evidence, coords_data.pop("field_evidence", {}))
        result.update(coords_data)
        confidence.update(conf)

        # --- Call 2: End Stats (stats + endgame screenshots) ---
        configured_tag = _configured_player_tag()
        readyup_tag = result.get("player_gamertag")
        disputed_identity = None
        if configured_tag and readyup_tag and configured_tag.casefold() != readyup_tag.strip().casefold():
            # Keep the ready-up pixels for review. Only the target player's
            # matching scoreboard heading can establish a full observed identity.
            disputed_identity = evidence.get("player_gamertag") or field_evidence(
                readyup_tag, method="readyup_ocr")
            result["player_gamertag"] = None
            confidence.pop("player_gamertag", None)
            evidence["player_gamertag"] = field_evidence(method="readyup_identity_mismatch", status="conflict")
            evidence["player_gamertag"]["observations"] = [disputed_identity]
        with scorecard_reader():
            stats_data = self._extract_stats(ss_dir, configured_tag or readyup_tag)
        conf = stats_data.pop("_confidence", {})
        _merge_field_evidence(evidence, stats_data.pop("field_evidence", {}))
        result.update(stats_data)
        confidence.update(conf)
        if disputed_identity is not None and result.get("player_gamertag") is not None:
            source = evidence["player_gamertag"]
            source["observations"] = [disputed_identity, *source.get("observations", [source.copy()])]

        # --- Derive fields ---
        if result["survived"] is not None:
            result["deaths"] = 0 if result["survived"] else 1
            evidence["deaths"] = {**evidence.get("survived", {}), "value": result["deaths"],
                                  "method": "terminal_outcome", "status": "observed"}

        # --- Build confidence report ---
        # Fields that matter for hybrid gate (skip metadata fields)
        gated_fields = [
            "map_name", "survived", "kills", "combatant_eliminations",
            "runner_eliminations", "crew_revives", "loot_value_total",
            "duration_seconds", "shell_name", "spawn_coordinates",
            "primary_weapon", "secondary_weapon",
        ]
        low_conf = []
        for field in gated_fields:
            if result.get(field) is not None:
                score = confidence.get(field, 0.0)
                if score < DEFAULT_CONFIDENCE_THRESHOLD:
                    low_conf.append(field)
            else:
                low_conf.append(field)

        result["_confidence"] = confidence
        result["_low_confidence_fields"] = low_conf
        unsupported = {"is_ranked", "squad_members", "killed_by", "killed_by_weapon",
                       "killed_by_damage", "damage_contributors"}
        for field, value in result.items():
            if field.startswith("_") or field.endswith("_found"):
                continue
            evidence.setdefault(field, field_evidence(
                value, method="local_extractor" if value is not None else "unreadable",
                status="unsupported" if field in unsupported and value is None else None,
            ))
        result["game_id"] = self.profile["id"]
        result["profile_version"] = self.profile["version"]
        result["field_evidence"] = evidence
        required = self.profile.get("required_fields", ["survived", "kills", "duration_seconds"])
        result["needs_review"] = any(result.get(field) is None
                                   or confidence.get(field, 0.0) < DEFAULT_CONFIDENCE_THRESHOLD
                                   for field in required)
        logger.info(
            f"Phase 1 complete: {len(confidence)} fields scored, "
            f"{len(low_conf)} below threshold ({DEFAULT_CONFIDENCE_THRESHOLD})"
        )
        if low_conf:
            logger.info(f"Low confidence fields: {low_conf}")

        return result

    def _extract_loadout(self, ss_dir: Path) -> dict:
        """Extract loadout info from readyup and deploy screenshots (Call 1A)."""
        extracted = {}
        confidence = {}
        evidence = {}

        # --- Map name from deploy screenshots ---
        for name in ["deploy.jpg", "deploy_1.jpg", "deploy_2.jpg", "deploy_3.jpg"]:
            path = ss_dir / name
            if not path.exists():
                continue

            img = _open_capture_image(path)
            if img is None:
                continue
            with closing(img):
                map_data = self.ocr.read_map_name(img)
            if map_data.get("map_name"):
                extracted["map_name"] = map_data["map_name"]
                confidence.update(map_data.get("_confidence", {}))
                evidence.update(map_data.get("field_evidence", {}))
                break

            checkpoint()
            frame = cv2.imread(str(path))
            if frame is not None:
                engine = self.engine
                checkpoint()
                map_name = engine.detect_map_name(frame)
                if map_name:
                    extracted["map_name"] = map_name
                    confidence["map_name"] = 0.85
                    evidence["map_name"] = field_evidence(map_name, method="template_map_name", image_path=str(path))
                    break

        # --- Readyup screen info ---
        for name in ["deploying.jpg", "run.jpg", "readyup_3.jpg", "readyup_2.jpg", "readyup_1.jpg", "readyup.jpg"]:
            path = ss_dir / name
            if not path.exists():
                continue

            img = _open_capture_image(path)
            if img is None:
                continue
            with closing(img):
                readyup_data = self.ocr.read_readyup(img)
            readyup_conf = readyup_data.pop("_confidence", {})
            sources = readyup_data.pop("field_evidence", {})
            for field in ("player_gamertag", "loadout_value", "map_name", "crew_size"):
                value = readyup_data.get(field)
                if value is None or (field == "map_name" and extracted.get(field) is not None):
                    if field in sources:
                        evidence.setdefault(field, sources[field])
                    continue
                extracted[field] = value
                if field in readyup_conf:
                    confidence[field] = readyup_conf[field]
                if field in sources:
                    evidence[field] = sources[field]
            break

        extracted["_confidence"] = confidence
        extracted["field_evidence"] = evidence
        return extracted

    def _extract_shell(self, ss_dir: Path) -> dict:
        """Classify the player's shell from character crop images (Call 2A)."""
        conf_map = {}
        for name in ("deploying.jpg", "run.jpg", "readyup_3.jpg", "readyup_2.jpg", "readyup_1.jpg", "readyup.jpg"):
            screenshot = ss_dir / name
            if not screenshot.is_file():
                continue
            image = _open_capture_image(screenshot)
            if image is None:
                continue
            with closing(image):
                recognized = self.ocr.read_shell_name(image)
            if recognized.get("shell_name") is not None:
                return recognized

        # Look for character crop files (named *_char.jpg)
        char_crops = sorted([
            f for f in ss_dir.iterdir()
            if f.name.endswith("_char.jpg") and f.suffix == ".jpg"
        ])

        if not char_crops:
            # Also check for character_crop.jpg naming
            crop = ss_dir / "character_crop.jpg"
            if crop.exists():
                char_crops = [crop]

        if char_crops and not self.ocr.allow_heavy_ocr:
            return {"shell_name": None, "_confidence": {}, "field_evidence": {
                "shell_name": field_evidence(method="model_disabled_for_resource_mode", image_path=str(char_crops[0]))}}

        # The small manifest avoids loading PyTorch for a known-incomplete model.
        if char_crops and self.shell_classifier is None:
            manifest = Path(__file__).parent / "models" / "shell_classes.json"
            try:
                classes = json.loads(manifest.read_text(encoding="utf-8"))
                available = {name.casefold() for name in classes.values()}
                missing = [name for name in self.profile.get("shells", [])
                           if name.casefold() not in available]
                if missing:
                    return {"shell_name": None, "_confidence": {}, "field_evidence": {
                        "shell_name": field_evidence(method="classifier_vocab_incomplete",
                            image_path=str(char_crops[0]),
                            raw_text="Checkpoint manifest is missing profile classes: " + ", ".join(missing))}}
            except (OSError, ValueError, AttributeError):
                logger.debug("Classifier manifest unavailable; checking checkpoint", exc_info=True)

        for crop_path in char_crops:
            try:
                if self.shell_classifier is None:
                    checkpoint()
                    from .shell_classifier import ShellClassifier
                    self.shell_classifier = ShellClassifier()
                checkpoint_classes = {name.casefold() for name in self.shell_classifier.class_names}
                missing = [name for name in self.profile.get("shells", [])
                           if name.casefold() not in checkpoint_classes]
                if missing:
                    return {"shell_name": None, "_confidence": {}, "field_evidence": {
                        "shell_name": field_evidence(method="classifier_vocab_incomplete",
                            image_path=str(crop_path),
                            raw_text="Checkpoint is missing profile classes: " + ", ".join(missing))}}
                checkpoint()
                shell_name, shell_conf = self.shell_classifier.predict(crop_path)
                if shell_conf >= 0.5:
                    logger.info(
                        "Shell classified: %s (%.1f%%) from %s",
                        shell_name, shell_conf * 100, crop_path.name,
                    )
                    conf_map["shell_name"] = round(shell_conf, 2)
                    return {"shell_name": shell_name, "_confidence": conf_map,
                            "field_evidence": {"shell_name": field_evidence(
                                shell_name, method="mobilenet_v2", confidence=shell_conf,
                                image_path=str(crop_path))}}
                else:
                    logger.info(
                        "Shell prediction below threshold: %s (%.1f%%) from %s",
                        shell_name, shell_conf * 100, crop_path.name,
                    )
            except Exception:
                logger.warning("Shell classification failed for %s", crop_path.name, exc_info=True)

        return {"_confidence": conf_map}

    def _extract_coordinates(self, ss_dir: Path) -> dict:
        """Extract spawn coordinates from deploy screenshots (Call 3A)."""
        for name in ["deploy_1.jpg", "deploy_2.jpg", "deploy_3.jpg", "deploy.jpg"]:
            path = ss_dir / name
            if not path.exists():
                continue

            # Phase-labelled captures already identify deployment. A template gate
            # adds no coordinate evidence and unnecessarily loads image assets.
            img = _open_capture_image(path)
            if img is None:
                continue
            with closing(img):
                coords_data = self.ocr.read_spawn_coordinates(img)
            if coords_data.get("spawn_coordinates"):
                return coords_data

        return {"_confidence": {}}

    def _extract_stats(self, ss_dir: Path, player_gamertag: str | None = None) -> dict:
        """Extract end-of-run stats from stats/endgame screenshots (Call 2)."""
        if not player_gamertag:
            player_gamertag = _configured_player_tag()
        extracted = {}
        confidence = {}
        evidence = {}

        # --- Stats tab screenshots (primary source) ---
        stats_files = sorted([
            f for f in ss_dir.iterdir()
            if f.name.lower().startswith(("stats", "result", "postgame", "transition", "loadout", "progress"))
            and "crop" not in f.name.lower() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
        ])

        seen = set()
        outcome_disputed = False
        if stats_files:
            observations = {}
            for screenshot in reversed(stats_files):
                img = _open_capture_image(screenshot, seen)
                if img is None:
                    continue
                with closing(img):
                    data = self.ocr.read_report(img, player_gamertag=player_gamertag)
                scores = data.pop("_confidence", {})
                sources = data.pop("field_evidence", {})
                outcome_source = sources.get("survived", {})
                if outcome_source.get("status") == "conflict" or outcome_source.get("method") == "unconfirmed_player_panel":
                    outcome_disputed = True
                # Readers may omit a null-valued field while retaining its failed
                # observation. Keep that provenance independently of data keys.
                for field, source in sources.items():
                    evidence.setdefault(field, source)
                for field, value in data.items():
                    if value is not None and value != []:
                        observations.setdefault(field, []).append((value, scores.get(field, 0), sources.get(field)))
            for field, candidates in observations.items():
                # Conflicting frames require a repeated reading. Ties stay unknown.
                groups = []
                for candidate in candidates:
                    group = next((group for group in groups if group[0][0] == candidate[0]), None)
                    if group is None:
                        groups.append([candidate])
                    else:
                        group.append(candidate)
                groups.sort(key=len, reverse=True)
                if len(groups) > 1 and len(groups[0]) <= len(groups[1]):
                    # Keep a representative source per distinct reading, so the
                    # unresolved value can be reviewed against its actual pixels.
                    alternatives = [group[0][2] or field_evidence(group[0][0]) for group in groups[:8]]
                    evidence[field] = {**alternatives[0], "status": "conflict", "value": None,
                                       "confidence": None, "method": "conflicting_screenshots",
                                       "observations": alternatives}
                    if field == "survived":
                        outcome_disputed = True
                    continue
                value, score, source = max(groups[0], key=lambda item: item[1])
                extracted[field] = value
                confidence[field] = score
                evidence[field] = source or field_evidence(value, method="local_extractor")
            # Recompute totals after merging their components across screenshots.
            combatant = extracted.get("combatant_eliminations")
            runner = extracted.get("runner_eliminations")
            extracted["kills"] = combatant + runner if combatant is not None and runner is not None else None
            evidence["kills"] = field_evidence(extracted["kills"], method="sum_observed_eliminations")
            confidence["kills"] = min(confidence.get("combatant_eliminations", 0), confidence.get("runner_eliminations", 0))
            extracted["stats_tab_found"] = any(extracted.get(field) is not None for field in self.ocr.stat_labels)
            extracted["loadout_tab_found"] = any(extracted.get(field) is not None
                                                 for field in ("primary_weapon", "secondary_weapon"))

        # --- Endgame screenshot (survived detection fallback) ---
        endgame = ss_dir / "endgame.jpg"
        if endgame.is_file() and extracted.get("survived") is None and not outcome_disputed:
            image = _open_capture_image(endgame, seen)
            if image is not None:
                with closing(image):
                    reading = self.ocr.read_stats_tab(image, player_gamertag=player_gamertag)
                survived = reading.get("survived")
                if isinstance(survived, bool):
                    extracted["survived"] = survived
                    confidence["survived"] = reading["_confidence"]["survived"]
                    evidence["survived"] = reading["field_evidence"]["survived"]
        if (stats_files or endgame.is_file()) and not seen:
            raise ValueError("No result screenshot could be decoded. The original files are available for retry.")

        extracted["_confidence"] = confidence
        extracted["field_evidence"] = evidence
        return extracted

    # =========================================================================
    # Phase 2: Grade + Summary (replaces Claude video analysis)
    # =========================================================================

    def process_phase2(self, stats: dict, video_path: str | None = None,
                       audio_path: str | None = None) -> dict:
        """
        Generate grade, summary, and highlights from extracted stats + video.

        Replaces Claude Phase 2. Uses:
        - Rule-based grading
        - Template-based summaries
        - HUD detection + audio analysis for highlights (if video provided)

        Parameters
        ----------
        stats : dict from process_phase1()
        video_path : optional path to the run's video file for highlight detection
        audio_path : optional sidecar WAV path for audio analysis

        Returns
        -------
        dict with: grade, summary, highlights, audio_segments
        """
        if stats.get("needs_review") or stats.get("survived") is None:
            return {"grade": None, "summary": None, "highlights": [],
                    "audio_segments": 0, "combat_intensity": 0.0}

        # Detect highlights from video (HUD + audio)
        highlights = []
        audio_segments = []
        combat_intensity = 0.0

        if video_path:
            try:
                from .highlight_detector import HighlightDetector

                detector = HighlightDetector()
                highlights = detector.detect(video_path, stats=stats, audio_path=audio_path)
                logger.info(f"Detected {len(highlights)} highlights from video")

                # Reuse audio segments from highlight detector (avoids double extraction)
                audio_segments = getattr(detector, "last_audio_segments", [])
                if audio_segments:
                    combat_segs = [s for s in audio_segments if s.is_combat]
                    combat_intensity = (
                        sum(s.intensity for s in combat_segs) / len(combat_segs)
                        if combat_segs else 0.0
                    )
                    logger.info(
                        f"Audio: {len(audio_segments)} segments, "
                        f"{len(combat_segs)} combat, intensity={combat_intensity:.2f}"
                    )
            except Exception as e:
                logger.error(f"Highlight/audio detection failed (non-fatal): {e}")

        grade = calculate_grade(
            survived=bool(stats.get("survived", False)),
            runner_kills=stats.get("runner_eliminations") or 0,
            combatant_kills=stats.get("combatant_eliminations") or 0,
            loot_value=stats.get("loot_value_total") or 0,
            crew_revives=stats.get("crew_revives") or 0,
            duration_seconds=stats.get("duration_seconds") or 0,
            combat_intensity=combat_intensity,
        )

        summary_input = {**stats, "grade": grade}
        summary = generate_summary(summary_input)

        return {
            "grade": grade,
            "summary": summary,
            "highlights": highlights,
            "audio_segments": len(audio_segments),
            "combat_intensity": round(combat_intensity, 2),
        }

    # =========================================================================
    # Full Pipeline (both phases)
    # =========================================================================

    def process_run(self, screenshots_dir: str | Path,
                    video_path: str | None = None, *, discover_video: bool = False) -> dict:
        """
        Process a complete run: extract stats, grade, summary, and highlights.

        Parameters
        ----------
        screenshots_dir : path to folder containing run screenshots
        video_path : optional path to run video for highlight detection

        Returns
        -------
        dict with all fields (stats + grade + summary + highlights)
        """
        # Phase 1
        stats = self.process_phase1(screenshots_dir)

        # Screenshot processing does not open a sibling recording implicitly.
        if video_path is None and discover_video:
            ss_dir = Path(screenshots_dir)
            parent = ss_dir.parent if ss_dir.name == "screenshots" else ss_dir
            for mp4 in parent.glob("*.mp4"):
                video_path = str(mp4)
                break

        # Phase 2
        phase2 = self.process_phase2(stats, video_path=video_path)
        stats.update(phase2)

        return stats


# =============================================================================
# CLI: Process a specific run or all runs
# =============================================================================

def process_single_run(run_dir: str):
    """Process a single run directory and print results."""
    proc = AlphaProcessor()
    ss_dir = Path(run_dir) / "screenshots" if (Path(run_dir) / "screenshots").exists() else Path(run_dir)

    print(f"Processing: {ss_dir}")
    result = proc.process_run(ss_dir)

    print(f"\n--- Results ---")
    for key, val in sorted(result.items()):
        if val is not None and val != [] and val != "":
            print(f"  {key}: {val}")


def process_all_runs():
    """Compare local output with unverified historical database values."""
    import os
    from .data_prep import CLIPS_DIR, get_db_runs, match_folder_to_run

    proc = AlphaProcessor()
    runs = get_db_runs()

    print("Comparing AlphaProcessor with unverified database history (agreement only)...\n")

    for folder in sorted(CLIPS_DIR.iterdir()):
        if not folder.name.startswith("run_"):
            continue
        ss_dir = folder / "screenshots"
        if not ss_dir.exists():
            continue

        run = match_folder_to_run(folder.name, runs)
        if not run:
            continue

        result = proc.process_run(ss_dir)

        # Compare key fields
        print(f"\n{folder.name} (run #{run['id']}):")
        fields = ["map_name", "survived", "kills", "loot_value_total",
                   "duration_seconds", "grade"]
        for f in fields:
            expected = run.get(f)
            actual = result.get(f)
            match = ""
            if expected is not None and actual is not None:
                if f == "survived":
                    match = "OK" if bool(actual) == bool(expected) else "MISS"
                elif f in ("loot_value_total", "duration_seconds"):
                    match = "OK" if actual is not None and abs(float(actual) - float(expected)) < 50 else "MISS"
                else:
                    match = "OK" if str(actual).lower() == str(expected).lower() else "MISS"
            print(f"  {f}: got={actual} expected={expected} {match}")

        # Show generated summary
        if result.get("summary"):
            print(f"  summary: {result['summary'][:120]}...")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        process_single_run(sys.argv[1])
    else:
        process_all_runs()
