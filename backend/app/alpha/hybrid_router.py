"""
Hybrid Router — Confidence-gate routing between Alpha (local) and Claude (API).

Runs the alpha pipeline first (free, fast, local). If any critical fields
fall below the confidence threshold, sends ONLY the relevant screenshot crops
to Claude for targeted extraction. Merges Claude's answers back in.

Modes:
  - "local"  : Alpha only, never calls Claude (default, zero cost)
  - "hybrid" : Alpha first, Claude fallback for low-confidence fields
  - "cloud"  : Claude only (original behavior, most expensive)

Usage:
    from .hybrid_router import HybridRouter
    router = HybridRouter(mode="hybrid")
    result = router.process_run(screenshots_dir, video_path=None)
"""

import json
import logging
import os
import math
from pathlib import Path

from PIL import Image

from .processor import AlphaProcessor, DEFAULT_CONFIDENCE_THRESHOLD
from .ocr_pipeline import field_evidence
from .contracts import extraction_schema, validate_extraction
from ..game_profiles import shell_identity_instructions
from ..phase1_control import checkpoint

logger = logging.getLogger(__name__)

# Fields worth sending to Claude if low confidence (others aren't worth the cost)
CRITICAL_FIELDS = {
    "survived", "kills", "combatant_eliminations", "runner_eliminations",
    "crew_revives", "loot_value_total", "duration_seconds",
    "map_name", "shell_name", "spawn_coordinates", "primary_weapon", "secondary_weapon",
}

# Fields that can be answered from specific screenshot crops
FIELD_TO_SCREENSHOT = {
    "survived": ["stats_", "endgame"],
    "kills": ["stats_"],
    "combatant_eliminations": ["stats_"],
    "runner_eliminations": ["stats_"],
    "crew_revives": ["stats_"],
    "loot_value_total": ["stats_"],
    "duration_seconds": ["stats_"],
    "map_name": ["deploy", "readyup"],
    "shell_name": ["readyup", "_char"],
    "spawn_coordinates": ["deploy"],
    "primary_weapon": ["loadout_", "stats_"],
    "secondary_weapon": ["loadout_", "stats_"],
}


def _build_targeted_prompt(low_fields: list[str], profile: dict) -> str:
    """Build a minimal Claude prompt that only asks for the fields we need."""
    field_descriptions = {
        "survived": '"survived": true/false (true if "EXFILTRATED" shown, false if eliminated)',
        "kills": '"kills": number (total Combatant + Runner Eliminations)',
        "combatant_eliminations": '"combatant_eliminations": number (PvE kills)',
        "runner_eliminations": '"runner_eliminations": number (PvP kills)',
        "crew_revives": '"crew_revives": number (teammates revived)',
        "loot_value_total": '"loot_value_total": number (Inventory Value)',
        "duration_seconds": '"duration_seconds": number (Run Time MM:SS converted to seconds)',
        "map_name": f'"map_name": string or null (allowed names: {json.dumps(profile.get("maps", []))})',
        "shell_name": '"shell_name": string or null. ' + shell_identity_instructions(profile),
        "spawn_coordinates": '"spawn_coordinates": [x, y] (two decimal numbers from deploy screen)',
        "primary_weapon": '"primary_weapon": "string" (weapon name from slot 1)',
        "secondary_weapon": '"secondary_weapon": "string" (weapon name from slot 2)',
    }

    fields_json = ",\n  ".join(
        field_descriptions.get(f, f'"{f}": value')
        for f in low_fields
    )

    return f"""These are Marathon (Bungie 2026) end-of-match screenshots.
I need ONLY these specific values — ignore everything else:

{{
  {fields_json}
}}

Return ONLY valid JSON with these fields. Use null if not visible."""


def _find_relevant_screenshots(ss_dir: Path, low_fields: list[str]) -> list[str]:
    """Find the minimum set of screenshots needed for the low-confidence fields."""
    needed_prefixes = set()
    for field in low_fields:
        prefixes = FIELD_TO_SCREENSHOT.get(field, [])
        needed_prefixes.update(prefixes)

    if not needed_prefixes:
        return []

    screenshots = []
    for f in sorted(ss_dir.iterdir()):
        if not f.suffix.lower() in (".jpg", ".jpeg", ".png"):
            continue
        for prefix in needed_prefixes:
            if prefix in f.name:
                screenshots.append(str(f))
                break

    # Cap at 4 images to keep Claude costs low
    return screenshots[:4]


def _format_image_list(image_paths: list[str]) -> str:
    """Return absolute paths for CLI prompts so Claude knows what to Read."""
    return "\n".join(f"- {os.path.abspath(p).replace(chr(92), '/')}" for p in image_paths)


class HybridRouter:
    """Route processing through Alpha, Claude, or both."""

    def __init__(self, mode: str = "alpha", confidence_threshold: float = None,
                 game_id: str = "marathon", allow_heavy_ocr: bool | None = None):
        """
        Parameters
        ----------
        mode : "alpha" (local only), "hybrid" (local + Claude fallback), or "claude" (cloud only)
        confidence_threshold : override for hybrid fallback threshold (default 0.8)
        """
        self.mode = mode
        self.threshold = DEFAULT_CONFIDENCE_THRESHOLD if confidence_threshold is None else confidence_threshold
        if not 0 <= self.threshold <= 1:
            raise ValueError("Confidence threshold must be between zero and one")
        self.game_id = game_id
        self.allow_heavy_ocr = allow_heavy_ocr
        self._alpha = None

    @property
    def alpha(self) -> AlphaProcessor:
        if self._alpha is None:
            self._alpha = AlphaProcessor(game_id=self.game_id, allow_heavy_ocr=self.allow_heavy_ocr)
        return self._alpha

    def process_run(self, screenshots_dir: str | Path,
                    video_path: str | None = None) -> dict:
        """Process a run using the configured mode.

        Returns the same schema as AlphaProcessor.process_run().
        """
        checkpoint()
        if self.mode == "claude":
            return self._process_cloud(screenshots_dir)

        # Alpha first (alpha or hybrid)
        result = self.alpha.process_run(screenshots_dir, video_path=video_path)

        if self.mode == "alpha":
            return result

        # Hybrid: check for low-confidence critical fields
        low_fields = sorted(field for field in CRITICAL_FIELDS
                            if result.get(field) is None
                            or result.get("_confidence", {}).get(field, 0) < self.threshold)

        if not low_fields:
            logger.info("Hybrid: all critical fields high confidence — no Claude call needed")
            result["_routing"] = "alpha_only"
            return result

        # Send targeted Claude call for just the low-confidence fields
        logger.info(f"Hybrid: {len(low_fields)} low-confidence critical fields, calling Claude")
        checkpoint()
        claude_result = self._targeted_claude_call(
            Path(screenshots_dir), low_fields
        )

        if claude_result:
            # Merge Claude answers into result (Claude overrides low-confidence alpha)
            corrected = []
            for field in low_fields:
                value = self._validated_value(field, claude_result.get(field))
                if value is not None:
                    old_val = result.get(field)
                    result[field] = value
                    result.setdefault("_confidence", {}).pop(field, None)
                    result.setdefault("field_evidence", {})[field] = field_evidence(
                        value, method="claude_unverified")
                    corrected.append(field)
                    logger.info(f"Hybrid override: {field}: {old_val} → {value}")

            # Recalculate derived fields
            if "kills" in low_fields or "combatant_eliminations" in low_fields or "runner_eliminations" in low_fields:
                ce = result.get("combatant_eliminations")
                re_ = result.get("runner_eliminations")
                result["kills"] = ce + re_ if ce is not None and re_ is not None else None
                result.setdefault("field_evidence", {})["kills"] = field_evidence(
                    result["kills"], method="sum_observed_eliminations")

            if "survived" in low_fields and result.get("survived") is not None:
                result["deaths"] = 0 if result["survived"] else 1

            required = self.alpha.profile.get("required_fields", [])
            result["needs_review"] = any(
                result.get(field) is None
                or result.get("_confidence", {}).get(field, 0.0) < self.threshold
                or result.get("field_evidence", {}).get(field, {}).get("method") == "claude_unverified"
                for field in required
            )
            if result["needs_review"]:
                result["grade"] = None
                result["summary"] = None

            result["_low_confidence_fields"] = sorted(
                field for field in CRITICAL_FIELDS
                if result.get(field) is None or result.get("_confidence", {}).get(field, 0) < self.threshold
            )
            result["_routing"] = "hybrid"
            result["_claude_fields"] = corrected
        else:
            result["_routing"] = "alpha_fallback"
            logger.warning("Hybrid: Claude call failed, using alpha results as-is")

        return result

    def _validated_value(self, field: str, value):
        """Accept only the requested field's type and the active game's vocabulary."""
        if value is None:
            return None
        if field == "survived":
            return value if type(value) is bool else None
        if field in {"kills", "combatant_eliminations", "runner_eliminations",
                     "crew_revives", "duration_seconds", "loot_value_total"}:
            if type(value) not in (int, float) or not math.isfinite(value):
                return None
            if field != "loot_value_total" and value < 0:
                return None
            if field != "loot_value_total" and int(value) != value:
                return None
            return value if field == "loot_value_total" else int(value)
        if field == "spawn_coordinates":
            if not isinstance(value, list) or len(value) != 2:
                return None
            if all(type(item) in (int, float) and math.isfinite(item) for item in value):
                return value
            return None
        if not isinstance(value, str) or not value.strip():
            return None
        vocabulary = {"map_name": "maps", "shell_name": "shells"}.get(field)
        if vocabulary:
            return next((name for name in self.alpha.profile.get(vocabulary, [])
                         if name.casefold() == value.strip().casefold()), None)
        return value.strip()[:200]

    def _targeted_claude_call(self, ss_dir: Path, low_fields: list[str]) -> dict | None:
        """Send a minimal Claude call for specific low-confidence fields.

        Returns parsed dict of just the requested fields, or None on failure.
        """
        screenshots = _find_relevant_screenshots(ss_dir, low_fields)
        if not screenshots:
            logger.warning("No relevant screenshots found for Claude fallback")
            return None

        prompt = _build_targeted_prompt(low_fields, self.alpha.profile)

        try:
            from ..ai_client import run_api_prompt, run_cli_prompt, prefer_cli

            checkpoint()
            if prefer_cli():
                # CLI mode: write screenshots to temp, reference in prompt
                prompt_with_files = (
                    f"{prompt}\n\nRead these screenshot files first:\n"
                    f"{_format_image_list(screenshots)}"
                )
                response = run_cli_prompt(
                    prompt_with_files,
                    purpose="capture",
                    work_dir=str(ss_dir),
                    allowed_tools=["Read"],
                    timeout=60,
                )
            else:
                response = run_api_prompt(
                    prompt,
                    images=screenshots,
                    purpose="capture",
                    max_tokens=512,
                    response_schema=extraction_schema(low_fields),
                )

            # Parse JSON from response
            text = response.strip()
            # Strip markdown fences if present
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
                if text.endswith("```"):
                    text = text[:-3]
                text = text.strip()

            parsed = validate_extraction(json.loads(text), low_fields, profile=self.alpha.profile)
            if not isinstance(parsed, dict):
                raise ValueError("Extraction response must be a JSON object")
            logger.info(f"Claude targeted response: {parsed}")
            return parsed

        except json.JSONDecodeError as e:
            logger.error(f"Claude returned invalid JSON: {e}")
            return None
        except Exception as e:
            logger.error(f"Claude targeted call failed: {e}")
            return None

    def _process_cloud(self, screenshots_dir: str | Path) -> dict:
        """Full Claude-only processing (original behavior).

        Uses the API client directly (sync) to avoid async event loop issues.
        """
        ss_dir = Path(screenshots_dir)
        image_paths = sorted([
            str(f) for f in ss_dir.iterdir()
            if f.suffix.lower() in (".jpg", ".jpeg", ".png")
        ])

        if not image_paths:
            return {"error": "No screenshots found"}

        try:
            from ..ai_client import run_api_prompt, run_cli_prompt, prefer_cli
            from ..api.screenshot import screenshot_parse_prompt

            prompt = screenshot_parse_prompt(self.alpha.profile)

            checkpoint()
            if prefer_cli():
                prompt_with_files = (
                    f"{prompt}\n\nRead these screenshot files first:\n"
                    f"{_format_image_list(image_paths)}"
                )
                response = run_cli_prompt(
                    prompt_with_files,
                    purpose="capture",
                    work_dir=str(ss_dir),
                    allowed_tools=["Read"],
                    timeout=120,
                )
            else:
                response = run_api_prompt(
                    prompt,
                    images=image_paths,
                    purpose="capture",
                    response_schema=extraction_schema(),
                )

            text = response.strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
                if text.endswith("```"):
                    text = text[:-3]
                text = text.strip()
            result = validate_extraction(json.loads(text), profile=self.alpha.profile)
            if not isinstance(result, dict):
                raise ValueError("Extraction response must be a JSON object")
            for field in CRITICAL_FIELDS:
                result[field] = self._validated_value(field, result.get(field))
            if result.get("shell_name") is None and result.get("runner_name"):
                result["shell_name"] = self._validated_value("shell_name", result["runner_name"])
            components = (result.get("combatant_eliminations"), result.get("runner_eliminations"))
            result["kills"] = sum(components) if all(value is not None for value in components) else None
            result["deaths"] = None if result.get("survived") is None else int(not result["survived"])
            result["game_id"] = self.alpha.profile["id"]
            result["profile_version"] = self.alpha.profile["version"]
            result["field_evidence"] = {field: field_evidence(value, method="claude_unverified")
                                        for field, value in result.items() if field in extraction_schema().model_fields}
            result["needs_review"] = True
            result["_routing"] = "cloud"
            return result
        except Exception as e:
            logger.error(f"Cloud processing failed: {e}")
            return {"error": str(e), "_routing": "cloud_failed"}


def get_processing_mode() -> str:
    """Read processing mode from user settings.

    Returns "alpha", "hybrid", or "claude".
    """
    try:
        from ..api.settings_api import get_config_value
        mode = get_config_value("processor_mode")
        if mode in ("alpha", "hybrid", "claude"):
            return mode
    except Exception:
        pass
    return "alpha"


def create_router() -> HybridRouter:
    """Create a HybridRouter with the user's configured mode."""
    mode = get_processing_mode()
    logger.info(f"Creating HybridRouter in '{mode}' mode")
    return HybridRouter(mode=mode)
