"""
Alpha OCR Pipeline — Extract game stats from screenshots using Windows OCR.

Replaces Claude API calls for text extraction. Uses winocr (Windows.Media.Ocr)
at known crop positions to read stat values, gamertags, coordinates, and more.

Usage:
    from .ocr_pipeline import AlphaOCR
    ocr = AlphaOCR()
    coords = ocr.read_spawn_coordinates(deploy_image)
    stats = ocr.read_stats_tab(stats_image)
"""

import asyncio
import logging
import os
import re
import math
import importlib.util
import threading
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

from ..phase1_control import checkpoint
from ..processing_control import controlled_work_active, should_pause_or_cancel

logger = logging.getLogger(__name__)

# Try to import winocr, fall back gracefully
try:
    from winocr import recognize_pil, recognize_pil_sync
    WINOCR_AVAILABLE = True
except ImportError:
    WINOCR_AVAILABLE = False
    logger.warning("winocr not available — OCR will not function")

# EasyOCR as fallback for single-digit values
EASYOCR_AVAILABLE = importlib.util.find_spec("easyocr") is not None
_easyocr_reader = None
_easyocr_init_lock = threading.Lock()


def _get_easyocr():
    global _easyocr_reader
    while _easyocr_reader is None:
        checkpoint()
        if not _easyocr_init_lock.acquire(timeout=0.2):
            continue  # A waiting worker can still park or cancel at its next checkpoint.
        try:
            if _easyocr_reader is None and not should_pause_or_cancel():
                import easyocr
                if not should_pause_or_cancel():
                    _easyocr_reader = easyocr.Reader(["en"], gpu=False, verbose=False, download_enabled=False)
        finally:
            _easyocr_init_lock.release()
    checkpoint()
    return _easyocr_reader

# Tesseract for single-digit and full-row stat reading
TESSERACT_AVAILABLE = False
try:
    import pytesseract
    # Find tesseract binary
    for tess_path in [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Tesseract-OCR", "tesseract.exe"),
    ]:
        if Path(tess_path).exists():
            pytesseract.pytesseract.tesseract_cmd = tess_path
            TESSERACT_AVAILABLE = True
            logger.info(f"Tesseract found at {tess_path}")
            break
    if not TESSERACT_AVAILABLE:
        # Try PATH
        import shutil
        if shutil.which("tesseract"):
            TESSERACT_AVAILABLE = True
            logger.info("Tesseract found in PATH")
except ImportError:
    pass

if not TESSERACT_AVAILABLE:
    logger.warning("Tesseract not available — install for best stat detection")


# --- Crop Regions (percentage of full frame) ---
# These match the positions observed in actual Marathon screenshots.

REGIONS = {
    # Deploy loading screen
    "deploy_map_name":   (0.30, 0.42, 0.70, 0.55),   # Map name text
    "deploy_coords":     (0.38, 0.56, 0.62, 0.66),   # Coordinate numbers (green text below map)
    "deploy_full_text":  (0.30, 0.35, 0.70, 0.70),   # Everything on deploy screen

    # Readyup screen
    "readyup_gamertag":  (0.38, 0.02, 0.62, 0.06),   # Gamertag above shell head
    "readyup_loadout":   (0.42, 0.37, 0.55, 0.42),   # Loadout value (e.g. "$1.3K")
    "readyup_map_crew":  (0.30, 0.82, 0.70, 0.88),   # Map name + Crew size bar

    # Stats tab — CALIBRATED from actual screenshots (2026-03-28)
    # Best approach: OCR the full center column block, then parse structured text.
    # The block contains: banner + 4 stat rows + run time, all in one clean region.
    "stats_center_block": (0.33, 0.53, 0.67, 0.87),  # Full center column: banner + all stats + run time
    "stats_run_time":     (0.38, 0.83, 0.62, 0.88),  # Run Time row (also inside center_block)

    # Individual columns for trio — OCR full block per column
    "stats_left_block":   (0.03, 0.53, 0.32, 0.87),  # Left squad member stats
    "stats_right_block":  (0.68, 0.53, 0.97, 0.87),  # Right squad member stats

    # Gamertags (slightly below top bar)
    "gamertag_center":    (0.38, 0.05, 0.62, 0.10),   # Center player gamertag
    "gamertag_left":      (0.03, 0.05, 0.30, 0.10),   # Left squad gamertag
    "gamertag_right":     (0.70, 0.05, 0.97, 0.10),   # Right squad gamertag

    # Top bar (level pill + vault info)
    "top_bar":            (0.01, 0.005, 0.30, 0.035),  # Level + vault pills
    "top_level":          (0.01, 0.005, 0.08, 0.035),  # Level number in green circle
    "top_vault":          (0.12, 0.005, 0.30, 0.035),  # Vault/currency display

    # LOADOUT tab regions
    "loadout_weapon_1":   (0.50, 0.06, 0.80, 0.12),   # Primary weapon name
    "loadout_weapon_2":   (0.50, 0.25, 0.80, 0.31),   # Secondary weapon name
    "loadout_wallet":     (0.05, 0.92, 0.35, 0.97),   # Wallet balance at bottom

    # Death screen damage widget (right side)
    "damage_widget":      (0.74, 0.17, 0.97, 0.75),   # Full damage widget
}


def _crop_pil(img: Image.Image, region: tuple) -> Image.Image:
    """Crop a PIL image using percentage-based coordinates."""
    w, h = img.size
    return img.crop((
        int(w * region[0]),
        int(h * region[1]),
        int(w * region[2]),
        int(h * region[3]),
    ))


def _preprocess_for_ocr(img: Image.Image, invert_if_dark: bool = True,
                         min_width: int = 800) -> Image.Image:
    """Preprocess image for optimal OCR accuracy."""
    arr = np.array(img)

    # Convert to grayscale
    if len(arr.shape) == 3:
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    else:
        gray = arr

    # Invert if predominantly dark (light text on dark bg)
    if invert_if_dark and gray.mean() < 128:
        gray = cv2.bitwise_not(gray)

    # Upscale small images
    h, w = gray.shape
    if w < min_width:
        scale = min_width / w
        gray = cv2.resize(gray, (int(w * scale), int(h * scale)),
                          interpolation=cv2.INTER_LANCZOS4)

    # Add white border for edge text
    gray = cv2.copyMakeBorder(gray, 15, 15, 15, 15,
                               cv2.BORDER_CONSTANT, value=255)

    return Image.fromarray(gray)


async def _ocr_async(img: Image.Image, lang: str = "en") -> str:
    """Run winocr on a PIL image, return recognized text."""
    if not WINOCR_AVAILABLE:
        return ""
    try:
        result = await recognize_pil(img, lang=lang)
        return result.text.strip() if result and result.text else ""
    except Exception:
        logger.warning("Windows OCR could not read this image", exc_info=True)
        return ""


def _ocr_sync(img: Image.Image, lang: str = "en") -> str:
    """Synchronous wrapper for winocr."""
    checkpoint()
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # If already in async context, create new loop in thread
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                result = pool.submit(lambda: asyncio.run(_ocr_async(img, lang))).result()
        else:
            result = loop.run_until_complete(_ocr_async(img, lang))
    except RuntimeError:
        result = asyncio.run(_ocr_async(img, lang))
    checkpoint()
    return result


def _ocr_layout_sync(img: Image.Image, lang: str = "en") -> list[dict]:
    """Read word boxes once per result screenshot, in original image pixels."""
    if not WINOCR_AVAILABLE:
        return []
    checkpoint()
    scale = min(1.0, 2560 / max(img.size))
    preview = img
    if scale < 1:
        preview = img.resize((round(img.width * scale), round(img.height * scale)), Image.Resampling.LANCZOS)
    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            result = recognize_pil_sync(preview, lang)
        else:
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(recognize_pil_sync, preview, lang).result()
        # Keep the completed native read on this stack if the match started
        # inside Windows OCR. Parse it once when the worker is released.
        checkpoint()
        words = []
        for line in result.get("lines", []):
            for word in line.get("words", []):
                rect = word.get("bounding_rect", {})
                x, y = rect.get("x", 0), rect.get("y", 0)
                width, height = rect.get("width", 0), rect.get("height", 0)
                if width > 0 and height > 0:
                    words.append({"text": word["text"], "bbox": [
                        round(x / scale), round(y / scale),
                        round((x + width) / scale), round((y + height) / scale),
                    ]})
        return words
    except Exception:
        logger.warning("Full-frame OCR layout unavailable", exc_info=True)
        return []


_scorecard_library = ContextVar("scorecard_tesseract_library", default=None)


@contextmanager
def scorecard_reader():
    """Keep the native OCR process within the lifetime of a guarded LOW stats job."""
    library = None
    if TESSERACT_AVAILABLE and controlled_work_active() and os.name == "nt":
        from ..api.settings_api import get_config_value
        if get_config_value("resource_mode") == "low":
            from .tesseract_native import installed_library
            library = installed_library(pytesseract.pytesseract.tesseract_cmd)
    token = _scorecard_library.set(library)
    try:
        yield
    finally:
        _scorecard_library.reset(token)
        if library:
            from . import easyocr_worker
            easyocr_worker.release(library=library)


def _tesseract_text(img: Image.Image, *, config: str) -> str:
    checkpoint()
    library = _scorecard_library.get()
    if library and img.mode == "L" and not img.info:
        from .tesseract_native import crop_options
        if crop_options(config) is not None:
            from . import easyocr_worker
            try:
                text = easyocr_worker.read_tesseract(img, library, config)
            except (OSError, RuntimeError, ValueError) as error:
                logger.info("Using the Tesseract CLI for this scorecard after native OCR failed: %s", error)
                _scorecard_library.set(None)
                easyocr_worker.release(library=library)
                checkpoint()
            else:
                checkpoint()
                return text
    text = pytesseract.image_to_string(img, config=config)
    checkpoint()
    return text


def _normalized_label(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def _phrase_matches(tokens: list[dict], aliases) -> list[dict]:
    """Locate complete adjacent words, keeping their original pixel bounds."""
    if isinstance(aliases, str):
        aliases = [aliases]
    matches = []
    for alias in aliases:
        expected = _normalized_label(alias).split()
        for start in range(len(tokens)):
            phrase = []
            for last in range(start, min(len(tokens), start + len(expected))):
                box = tokens[last]["bbox"]
                if last > start and box[0] - tokens[last - 1]["bbox"][2] > max(20, (box[3] - box[1]) * 4):
                    break
                phrase.extend(_normalized_label(tokens[last]["text"]).split())
                if phrase == expected:
                    selected = tokens[start:last + 1]
                    matches.append({
                        "bbox": [min(item["bbox"][0] for item in selected),
                                 min(item["bbox"][1] for item in selected),
                                 max(item["bbox"][2] for item in selected),
                                 max(item["bbox"][3] for item in selected)],
                        "last": last,
                        "text": " ".join(item["text"] for item in selected),
                    })
                    break
                if len(phrase) >= len(expected):
                    break
    return matches


def _word_rows(words: list[dict]) -> list[dict]:
    rows = []
    for word in sorted(words, key=lambda item: (item["bbox"][1], item["bbox"][0])):
        box = word["bbox"]
        center_y = (box[1] + box[3]) / 2
        row = next((row for row in rows
                    if abs(row["center_y"] - center_y) <= max(6, (box[3] - box[1]) * 0.6)), None)
        if row is None:
            row = {"center_y": center_y, "words": []}
            rows.append(row)
        row["words"].append(word)
    for row in rows:
        row["words"].sort(key=lambda item: item["bbox"][0])
    return rows


def _player_headers(rows, above, expected):
    """Keep account punctuation and rejoin adjacent OCR tokens split at the #."""
    headers = []
    for row in rows:
        words = row["words"]
        index = 0
        while index < len(words):
            start = index
            first = words[index]
            index += 1
            if first["bbox"][3] >= above:
                continue
            text = first["text"].strip()
            box = list(first["bbox"])
            while index < len(words):
                following = words[index]
                suffix = following["text"].strip()
                if following["bbox"][0] - box[2] > max(4, box[3] - box[1]):
                    break
                if not (("#" not in text and suffix.startswith("#"))
                        or (text.endswith("#") and re.fullmatch(r"\d{4}", suffix))):
                    break
                text += suffix
                box = [box[0], min(box[1], following["bbox"][1]),
                       following["bbox"][2], max(box[3], following["bbox"][3])]
                index += 1
            if text.casefold() != expected and not re.fullmatch(r".+#\d{4}", text):
                continue
            # A preceding word can belong to the same Bungie Name. Matching
            # just its final word and discriminator would credit another account.
            for previous in reversed(words[:start]):
                prior_box = previous["bbox"]
                if ("#" in previous["text"] or not previous["text"].strip()
                        or box[0] - prior_box[2] > max(4, (box[3] - box[1]) * .75)
                        or (not any(char.isalnum() for char in previous["text"])
                            and abs(prior_box[3] - first["bbox"][3]) > max(3, (box[3] - box[1]) * .3))):
                    break
                text = previous["text"].strip() + " " + text
                box = [prior_box[0], min(box[1], prior_box[1]), box[2], max(box[3], prior_box[3])]
            headers.append({"text": text, "bbox": box})
    return headers


def field_evidence(value=None, *, method="unreadable", confidence=None,
                   raw_text=None, image_path=None, bbox=None, status=None) -> dict:
    """Keep uncertainty and source pixels with a field, including explicit zero."""
    return {
        "value": value,
        "status": status or ("observed" if value is not None else "unknown"),
        "confidence": confidence,
        "method": method,
        "raw_text": raw_text,
        "image_path": image_path,
        "bbox": bbox,
        "source_seconds": None,
    }


def _matching_printed_zero(img, glyph, reference):
    """Match a slashed zero to a literal 0 in a directly recognized numeric word."""
    target = np.asarray(glyph) == 0
    height, width = target.shape
    # The slash divides the counter into an upper-left and a lower-right opening.
    _, _, components, centers = cv2.connectedComponentsWithStats((~target).astype(np.uint8))
    holes = sorted((centers[i] for i, (x, y, w, h, _) in enumerate(components)
                    if i and x > 0 and y > 0 and x + w < width and y + h < height),
                   key=lambda center: center[1])
    if (len(holes) != 2 or holes[1][0] - holes[0][0] < width * 0.1
            or holes[1][1] - holes[0][1] < height * 0.15):
        return None

    text = reference["raw_text"]
    left, top, right, bottom = reference["bbox"]
    pad = max(2, (bottom - top) // 4)
    left, top = max(0, left - pad), max(0, top - pad)
    patch = np.asarray(img.crop((left, top, min(img.width, right + pad),
                                min(img.height, bottom + pad))).convert("L"))
    threshold, ink = cv2.threshold(patch, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    if np.median(patch) > threshold:
        ink = cv2.bitwise_not(ink)
    _, _, components, _ = cv2.connectedComponentsWithStats(ink)
    boxes = sorted((x, y, w, h) for x, y, w, h, _ in components[1:])
    if len(boxes) != len(text):
        return None
    for char, (x, y, w, h) in zip(text, boxes):
        if char != "0" or (w, h) != (width, height):
            continue
        if x == 0 or y == 0 or x + w == ink.shape[1] or y + h == ink.shape[0]:
            continue
        sibling = ink[y:y + h, x:x + w] != 0
        # Same frame, same font size: allow a small antialiasing difference only.
        if np.count_nonzero(target & sibling) >= 0.9 * np.count_nonzero(target | sibling):
            return [int(left + x), int(top + y), int(left + x + w), int(top + y + h)]
    return None


def merge_reads(*readings) -> dict:
    """Combine complementary readers while preserving per-image disagreements."""
    def observations(*sources):
        unique = []
        for source in sources:
            prior = source.get("observations")
            candidates = prior if isinstance(prior, list) and prior else [source]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                # Flatten the observation envelope so it can never contain itself.
                copied = deepcopy({key: value for key, value in candidate.items() if key != "observations"})
                if copied not in unique:
                    unique.append(copied)
                if len(unique) == 8:
                    return unique
        return unique

    def copy_source(source):
        copied = deepcopy({key: value for key, value in source.items() if key != "observations"})
        if "observations" in source:
            copied["observations"] = observations(source)
        return copied

    result = {"_confidence": {}, "field_evidence": {}}
    conflicts = set()
    for reading in readings:
        sources = reading.get("field_evidence", {})
        for field, source in sources.items():
            result["field_evidence"].setdefault(field, copy_source(source))
        for field, value in reading.items():
            if field.startswith("_") or field == "field_evidence" or value is None:
                continue
            source = sources.get(field, field_evidence(value, method="local_extractor"))
            if field in conflicts:
                existing = result["field_evidence"][field]
                existing["observations"] = observations(existing, source)
                continue
            if result.get(field) is not None and result[field] != value:
                result[field] = None
                existing = result["field_evidence"][field]
                conflict = copy_source(existing)
                conflict.update(value=None, status="conflict", confidence=None, method="conflicting_readers",
                                observations=observations(existing, source))
                result["field_evidence"][field] = conflict
                result["_confidence"].pop(field, None)
                conflicts.add(field)
            elif field not in conflicts:
                result[field] = value
                result["field_evidence"][field] = copy_source(source)
                result["_confidence"][field] = reading.get("_confidence", {}).get(field, 0)
    return result


class AlphaOCR:
    """OCR engine for Marathon game screenshots."""

    def __init__(self, game_id: str = "marathon", allow_heavy_ocr: bool | None = None):
        try:
            from ..game_profiles import get_game_profile
            self.profile = get_game_profile(game_id)
        except ImportError:
            self.profile = {"id": game_id, "version": "legacy"}
        self.regions = {**REGIONS, **self.profile.get("regions", {})}
        self.stat_labels = {
            "combatant_eliminations": ["Combatant Eliminations"],
            "runner_eliminations": ["Runner Eliminations"],
            "crew_revives": ["Crew Revives"],
            "loot_value_total": ["Inventory Value"],
            "duration_seconds": ["Run Time"],
        }
        self.stat_labels = {field: self.profile.get("stat_labels", {}).get(field, aliases)
                            for field, aliases in self.stat_labels.items()}
        self._layout_image = None
        self._layout_words = []
        self.allow_heavy_ocr = allow_heavy_ocr is not False
        if self.allow_heavy_ocr:
            try:
                from ..api.settings_api import get_config_value
                self.allow_heavy_ocr = (get_config_value("resource_mode") != "low"
                                        and get_config_value("capture_mode") != "stats")
            except Exception:
                logger.debug("OCR resource preferences unavailable", exc_info=True)
        if not WINOCR_AVAILABLE:
            logger.error("winocr is not installed. Run: pip install winocr")

    def _read_layout(self, img: Image.Image, *, refresh=False, panel=None) -> list[dict]:
        if refresh or self._layout_image is None or self._layout_image() is not img:
            self._layout_words = _ocr_layout_sync(img)
            self._layout_image = weakref.ref(img)
        if panel is None:
            return self._layout_words
        left, right = panel
        return [word for word in self._layout_words if left <= word["bbox"][0] and word["bbox"][2] <= right]

    def _region_evidence(self, img, value, region, method, raw_text):
        return field_evidence(value, method=method, raw_text=raw_text,
                              image_path=getattr(img, "filename", None),
                              bbox=[round(img.width * region[0]), round(img.height * region[1]),
                                    round(img.width * region[2]), round(img.height * region[3])])

    def _profile_map_name(self, text):
        normalized = _normalized_label(text)
        matches = [name for name in self.profile.get("maps", [])
                   if re.search(r"\b" + re.escape(_normalized_label(name)) + r"\b", normalized)]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _enlarge_native_crop(crop):
        scale = max(1.0, min(4.0, 2560 / max(crop.size)))
        return crop.resize((round(crop.width * scale), round(crop.height * scale)), Image.Resampling.LANCZOS)

    # =========================================================================
    # Parsers (text -> structured data)
    # =========================================================================

    @staticmethod
    def _fix_slashed_zero(text: str) -> str:
        """Fix Marathon's slashed-zero font: Tesseract reads 0 as Q, O, or A."""
        # Only fix these characters when they appear where a digit is expected
        # (at the end of a stat line, after a label)
        # Replace Q/O/A with 0 when surrounded by digits or at end of number position
        result = text
        # "Q" at end of line (common: "Runner ELimtnattons Q" -> ...0)
        result = re.sub(r'\b[QO]\b', '0', result)
        # "A" at end of line when it looks like a number position
        result = re.sub(r'\bA$', '0', result)
        # "I" that should be "1" (only in number context, not in words)
        # Don't replace I in "Inventory" etc - only isolated I
        result = re.sub(r'(?<=\s)I(?=\s*$)', '1', result)
        return result

    @staticmethod
    def _parse_number(text: str) -> int | None:
        """Parse a number from OCR text. Handles commas, K suffix, negatives."""
        text = text.strip().replace(" ", "").replace("\n", "")

        # Handle "1.5K" -> 1500
        k_match = re.search(r'(-?[\d.]+)\s*[kK]', text)
        if k_match:
            try:
                return int(float(k_match.group(1)) * 1000)
            except (ValueError, OverflowError):
                return None

        # Handle comma-separated numbers: "1,248" -> 1248
        text = text.replace(",", "")

        # Handle dollar sign
        text = text.replace("$", "").replace("¢", "")

        # Extract first number (int or float)
        num_match = re.search(r'-?[\d]+\.?\d*', text)
        if num_match:
            try:
                val = float(num_match.group())
                return int(val) if math.isfinite(val) else None
            except (ValueError, OverflowError):
                return None

        return None

    @staticmethod
    def _parse_duration(text: str) -> int | None:
        """Parse MM:SS or M:SS format to total seconds."""
        text = text.strip().replace(" ", "")
        # Match MM:SS or M:SS (possibly with trailing icon/text)
        match = re.search(r'(\d{1,2}):(\d{2})', text)
        if match:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            if seconds < 60:
                return minutes * 60 + seconds
        return None

    @staticmethod
    def _parse_coordinates(text: str) -> list | None:
        """Parse spawn coordinates from deploy screen text."""
        # winocr often inserts spaces around dots: "251 . 992844" -> "251.992844"
        # Also handles "251 .992844" and "251. 992844"
        cleaned = re.sub(r'(\d)\s*\.\s*(\d)', r'\1.\2', text)
        cleaned = re.sub(r'[−–—]', '-', cleaned)
        cleaned = re.sub(r'-\s+(\d)', r'-\1', cleaned)

        # Coordinates appear as two decimal numbers
        # e.g., "251.992844 -357.184479" or on separate lines
        numbers = re.findall(r'-?\d+\.\d+', cleaned)
        if len(numbers) >= 2:
            coordinates = [float(numbers[0]), float(numbers[1])]
            if all(math.isfinite(value) for value in coordinates):
                return coordinates

        return None

    @staticmethod
    def _parse_map_name(text: str) -> str | None:
        """Parse map name from OCR text."""
        text_upper = text.upper().replace("\n", " ")
        for name in ["PERIMETER", "OUTPOST", "DIRE MARSH", "CRYO ARCHIVE"]:
            if name in text_upper:
                # Return proper case
                return name.title()
        # Fuzzy: check partial matches
        for name, display in [("PERIM", "Perimeter"), ("OUTPO", "Outpost"),
                               ("DIRE", "Dire Marsh"), ("MARSH", "Dire Marsh"),
                               ("CRYO", "Cryo Archive")]:
            if name in text_upper:
                return display
        return None

    @staticmethod
    def _parse_gamertag(text: str) -> str | None:
        """Parse a gamertag (may include #number suffix)."""
        text = text.strip()
        # Gamertags can have format "name#1234" or just "name"
        # Remove leading icons/symbols
        text = re.sub(r'^[^\w]+', '', text)
        # Remove trailing whitespace/symbols but keep #number
        text = re.sub(r'\s+$', '', text)
        if len(text) >= 2:
            return text
        return None

    # =========================================================================
    # High-Level OCR Functions
    # =========================================================================

    def read_spawn_coordinates(self, img: Image.Image) -> dict:
        """Read spawn coordinates from a deploy loading screen (blue or black).

        Returns dict with "spawn_coordinates" and "_confidence".
        """
        result = {"spawn_coordinates": None, "_confidence": {}, "field_evidence": {}}

        # Try the wider deploy text region first (has map name + subtitle + coords)
        crop_wide = _crop_pil(img, self.regions["deploy_full_text"])
        wide_4x = self._enlarge_native_crop(crop_wide)
        text_wide = _ocr_sync(wide_4x)
        logger.debug(f"Deploy text (4x): '{text_wide}'")

        coords = self._parse_coordinates(text_wide)
        if coords:
            result["spawn_coordinates"] = coords
            result["_confidence"]["spawn_coordinates"] = 0.85
            result["field_evidence"]["spawn_coordinates"] = self._region_evidence(
                img, coords, self.regions["deploy_full_text"], "winocr_coordinate_text", text_wide)
            return result

        # Fallback: tighter coordinate-only region
        crop_tight = _crop_pil(img, self.regions["deploy_coords"])
        tight_4x = self._enlarge_native_crop(crop_tight)
        text_tight = _ocr_sync(tight_4x)
        logger.debug(f"Deploy coords tight (4x): '{text_tight}'")

        coords = self._parse_coordinates(text_tight)
        if coords:
            result["spawn_coordinates"] = coords
            result["_confidence"]["spawn_coordinates"] = 0.75
            result["field_evidence"]["spawn_coordinates"] = self._region_evidence(
                img, coords, self.regions["deploy_coords"], "winocr_coordinate_text", text_tight)
            return result

        # Final fallback: preprocessed (inverted for dark backgrounds)
        processed = _preprocess_for_ocr(crop_wide)
        text_processed = _ocr_sync(processed)
        coords = self._parse_coordinates(text_processed)
        if coords:
            result["spawn_coordinates"] = coords
            result["_confidence"]["spawn_coordinates"] = 0.5
        result["field_evidence"]["spawn_coordinates"] = self._region_evidence(
            img, result["spawn_coordinates"], self.regions["deploy_full_text"], "winocr_coordinate_text", text_processed)
        return result

    def read_map_name(self, img: Image.Image) -> dict:
        """Read map name from a deploy loading screen.

        Returns dict with "map_name" and "_confidence".
        """
        crop = _crop_pil(img, self.regions["deploy_map_name"])
        processed = _preprocess_for_ocr(crop)
        text = _ocr_sync(processed)
        logger.debug(f"Map OCR raw: '{text}'")
        name = self._profile_map_name(text)
        conf = 0.85 if name else 0.0
        return {"map_name": name, "_confidence": {"map_name": conf}, "field_evidence": {
            "map_name": self._region_evidence(img, name, self.regions["deploy_map_name"], "winocr_map_name", text)}}

    @staticmethod
    def _read_value_by_pixels(img: Image.Image, region: tuple,
                               threshold: int = 100) -> int | None:
        """Retain the old helper's interface while preserving unreadable values."""
        return None

    def _read_numeric_crop(self, img: Image.Image, bbox: list[int], field: str,
                           context_bbox: list[int] | None = None, single_digit_check=None):
        """Recognize an anchored value without inventing a value for blank pixels."""
        crop = img.crop(tuple(bbox))
        scale = max(1.0, min(4.0, 2048 / crop.width, 256 / crop.height))
        if scale > 1:
            crop = crop.resize((round(crop.width * scale), round(crop.height * scale)),
                               Image.Resampling.LANCZOS)
        text = _ocr_sync(_preprocess_for_ocr(crop))
        value = self._stat_value(text, field)
        method = "winocr_anchor_crop"
        confidence = None
        if value is None and TESSERACT_AVAILABLE:
            if context_bbox is not None:
                row = img.crop(tuple(context_bbox))
                row_scale = max(1.0, min(4.0, 2048 / row.width, 256 / row.height))
                row = row.resize((round(row.width * row_scale), round(row.height * row_scale)),
                                 Image.Resampling.LANCZOS)
                text = _tesseract_text(_preprocess_for_ocr(row), config="--psm 7").strip()
                fixed = self._fix_slashed_zero(text)
                pattern = (r"(?<!\S)(\d{1,2}\s*:\s*\d{2})(?:\s+[ⓘiI0O])?\s*$"
                           if field == "duration_seconds" else r"(?<!\S)([-+]?\d[\d,]*(?:\.\d+)?[Kk]?)\s*$")
                number = re.search(pattern, fixed)
                if number and field == "duration_seconds":
                    prefix = _normalized_label(fixed[:number.start()])
                    if prefix not in {_normalized_label(alias) for alias in self.stat_labels[field]}:
                        number = None
                value = self._stat_value(number.group(1), field) if number else None
                method = "tesseract_labelled_anchor_row"
                if value is not None and field not in {"loot_value_total", "duration_seconds"} and 0 <= value < 10:
                    isolated = None
                    if single_digit_check is not None:
                        isolated = single_digit_check()
                        if isolated is not None and value == isolated[0]:
                            return value, text, "tesseract_row_and_glyph", None
                    # Two scales of the same labelled row can agree on a wrong digit.
                    alternate = img.crop(tuple(context_bbox))
                    alternate_scale = max(1.0, min(3.0, 4096 / alternate.width, 256 / alternate.height))
                    alternate = alternate.resize((round(alternate.width * alternate_scale),
                                                   round(alternate.height * alternate_scale)),
                                                  Image.Resampling.LANCZOS)
                    alternate_text = _tesseract_text(
                        _preprocess_for_ocr(alternate), config="--psm 7").strip()
                    alternate_number = re.search(pattern, self._fix_slashed_zero(alternate_text))
                    alternate_value = self._stat_value(alternate_number.group(1), field) if alternate_number else None
                    if value == alternate_value and isolated is not None:
                        return None, text + " | " + isolated[1], "ocr_value_crop_conflict", None
                    if value != alternate_value:
                        return None, text + " | " + alternate_text, "ocr_preprocessing_conflict", None
            else:
                text = _tesseract_text(
                    _preprocess_for_ocr(crop),
                    config="--psm 7 -c tessedit_char_whitelist=0123456789,:.Kk$+-"
                ).strip()
                value = self._stat_value(self._fix_slashed_zero(text), field)
                method = "tesseract_anchor_crop"
        if value is None and EASYOCR_AVAILABLE and self.allow_heavy_ocr:
            from .easyocr_worker import numeric_readings, readtext
            checkpoint()
            image = np.array(_preprocess_for_ocr(crop))
            readings = readtext(image) if controlled_work_active() else numeric_readings(_get_easyocr(), image)
            text = " ".join(item[0] for item in readings)
            value = self._stat_value(text, field)
            if readings:
                confidence = min(item[1] for item in readings)
            method = "easyocr_anchor_crop"
        return value, text, method, confidence

    def _stat_value(self, text: str, field: str) -> int | None:
        text = text.strip().replace(" ", "")
        text = re.sub(r"[−–—]", "-", text)
        text = text.translate(str.maketrans({"I": "1", "i": "1", "l": "1", "O": "0", "Q": "0"}))
        if field == "duration_seconds":
            if not re.fullmatch(r"\d{1,2}:\d{2}", text):
                return None
            return self._parse_duration(text)
        sign = r"[-+]?" if field == "loot_value_total" else ""
        if not re.fullmatch(sign + r"[$¢]?\d[\d,]*(?:\.\d+)?[Kk]?", text):
            return None
        return self._parse_number(text)

    @staticmethod
    def _aligned_stat_glyphs(img, label_box, value_edge, column_right, field):
        """Isolate complete value glyphs in the row of a selected player's card."""
        if field == "loot_value_total" or (field == "duration_seconds" and value_edge is None):
            return None
        clock = field == "duration_seconds"
        height = label_box[3] - label_box[1]
        x = label_box[2] if value_edge is None else max(label_box[2], value_edge - height * (8 if clock else 5))
        y = max(0, label_box[1] - height // 2)
        right = column_right if value_edge is None else min(column_right, value_edge + height // 2)
        bottom = min(img.height, label_box[3] + height // 2)
        if right <= x or bottom <= y:
            return None
        crop = img.crop((x, y, right, bottom)).convert("L")
        pixels = np.asarray(crop)
        threshold, ink = cv2.threshold(pixels, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        if np.median(pixels) > threshold:
            ink = cv2.bitwise_not(ink)
        contours, tree = cv2.findContours(ink, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
        if tree is None:
            return None
        shapes = [(cv2.boundingRect(shape), index) for index, shape in enumerate(contours)
                  if tree[0][index][3] == -1 and cv2.contourArea(shape) >= max(3, height * height * 0.015)]
        if not shapes:
            return None
        (left, top, width, glyph_height), index = max(shapes, key=lambda item: item[0][0])
        if clock:
            # The circled information icon has a detached mark inside its ring.
            child = tree[0][index][2]
            if child >= 0 and tree[0][child][2] >= 0 and 0.85 <= width / glyph_height <= 1.15:
                ink = ink[:, :left]
                shapes = [item for item in shapes if item[1] != index]
            boxes = sorted(box for box, _ in shapes)
            # M:SS or MM:SS has three or four complete digits and two stacked dots.
            if len(boxes) not in (5, 6):
                return None
            dots = boxes[-4:-2]
            if (any(not 0.45 * height <= h <= 1.45 * height for _, _, _, h in boxes[:-4] + boxes[-2:])
                    or any(w > height * .45 or h > height * .45 for _, _, w, h in dots)
                    or abs(dots[0][0] - dots[1][0]) > height * .12
                    or abs(dots[0][1] - dots[1][1]) < height * .15):
                return None
        else:
            # Require a single glyph, aligned to its siblings whenever they are visible.
            if (len(shapes) != 1 or not 0.45 * height <= glyph_height <= 1.45 * height
                    or left <= 0 or top <= 0 or top + glyph_height >= crop.height
                    or left + width >= crop.width
                    or (value_edge is not None and abs(x + left + width - value_edge) > height / 2)):
                return None
            if value_edge is None and cv2.boundingRect(ink) != (left, top, width, glyph_height):
                return None
        if not ink.size:
            return None
        left, top, width, glyph_height = cv2.boundingRect(ink)
        if (not width or not glyph_height or left <= 0 or top <= 0
                or left + width >= ink.shape[1] or top + glyph_height >= ink.shape[0]):
            return None
        glyphs = Image.fromarray(255 - ink[top:top + glyph_height, left:left + width])
        glyph_box = [x + left, y + top, x + left + width, y + top + glyph_height]
        return glyphs, crop, glyph_box

    def _read_aligned_stat(self, img, label_box, value_edge, column_right, field, *, single_pass=False):
        """Retry an unreadable, right-aligned value within the identified player's panel."""
        if not TESSERACT_AVAILABLE:
            return None
        isolated = self._aligned_stat_glyphs(img, label_box, value_edge, column_right, field)
        if isolated is None:
            return None
        glyphs, crop, glyph_box = isolated
        clock = field == "duration_seconds"
        whitelist = "0123456789:" if clock else "0123456789"
        config = "--psm 7 -c tessedit_char_whitelist=" + whitelist
        resized = glyphs.resize((glyphs.width * 2, glyphs.height * 2), Image.Resampling.LANCZOS)
        first = ImageOps.expand(resized, border=glyphs.height, fill=255)
        text = _tesseract_text(first, config=config).strip()
        if not re.fullmatch(r"\d{1,2}:\d{2}" if clock else r"\d", text):
            return None
        value = self._stat_value(text, field)
        if value is None:
            return None
        if single_pass:
            return value, text, glyph_box
        other = (_ocr_sync(first) if clock else _tesseract_text(
            _preprocess_for_ocr(crop, min_width=360), config=config))
        if self._stat_value(other, field) != value:
            return None
        return value, text, glyph_box

    def _confirm_partial_count(self, img, label_box, panel_right, field, raw_text):
        """Corroborate one labelled count when the panel has no other numeric alignment."""
        primary, separator, alternate = raw_text.partition(" | ")
        reading = re.fullmatch(r"(.+)\s+([0-9])", primary)
        if (not separator or not reading or re.search(r"\d", self._fix_slashed_zero(alternate))
                or _normalized_label(reading[1]) not in {_normalized_label(a) for a in self.stat_labels[field]}):
            return None
        isolated = self._aligned_stat_glyphs(img, label_box, None, panel_right, field)
        if isolated is None:
            return None
        glyph, _, box = isolated
        height = label_box[3] - label_box[1]
        if (not .7 * height <= glyph.height <= 1.3 * height or glyph.width > glyph.height
                or abs(box[1] + box[3] - label_box[1] - label_box[3]) > .7 * height):
            return None
        enlarged = glyph.resize((glyph.width * 2, glyph.height * 2), Image.Resampling.LANCZOS)
        isolated_text = _tesseract_text(
            ImageOps.expand(enlarged, border=glyph.height, fill=255), config="--psm 10").strip()
        if isolated_text == reading[2]:
            return int(isolated_text), raw_text + " | glyph " + isolated_text, box
        return None

    def _stats_from_layout(self, img: Image.Image, words: list[dict],
                           player_gamertag: str | None = None) -> tuple[dict, bool]:
        """Locate semantic labels across the image and associate their row values."""
        rows = _word_rows(words)

        anchors = []
        outcomes = []
        outcome_labels = self.profile.get("anchors", {})
        for row in rows:
            tokens = sorted(row["words"], key=lambda item: item["bbox"][0])
            for field, aliases in self.stat_labels.items():
                for match in _phrase_matches(tokens, aliases):
                    anchors.append({"field": field, "tokens": tokens, **match})
            for survived, aliases in (
                (True, outcome_labels.get("extracted", ["EXFILTRATED", "EXIT SUCCESSFUL"])),
                (False, outcome_labels.get("eliminated", ["ELIMINATED", "NEURAL LINK SEVERED"])),
            ):
                for match in _phrase_matches(tokens, aliases):
                    outcomes.append((match, survived))

        def unconfirmed_panel():
            return {"field_evidence": {
                field: field_evidence(method="unconfirmed_player_panel")
                for field in (*self.stat_labels, "survived", "kills", "player_gamertag")
            }}, True

        expected = player_gamertag.strip().casefold() if player_gamertag else None
        headers = _player_headers(rows, min((a["bbox"][1] for a in anchors), default=img.height), expected)
        if not anchors:
            if len(outcomes) == 1:
                word, survived = outcomes[0]
                left, top, right, bottom = word["bbox"]
                # The global outcome headline is centered and prominent. The same
                # word can appear in a player's feed or in a narrow results card.
                if (not headers and left <= img.width / 2 <= right
                        and top <= img.height * .55 and bottom >= img.height * .45
                        and bottom - top >= img.height * .03):
                    return {"survived": survived, "field_evidence": {"survived": field_evidence(
                        survived, method="winocr_outcome_anchor", raw_text=word["text"], bbox=word["bbox"])}}, True
            if outcomes or (headers and (len(headers) != 1 or headers[0]["text"].casefold() != expected)):
                return unconfirmed_panel()
            return {}, False

        # Identify columns from label positions, so a moved panel keeps its identity.
        columns = []
        tolerance = max(12, img.width * 0.055)
        for anchor in sorted(anchors, key=lambda item: item["bbox"][0]):
            left = anchor["bbox"][0]
            if not columns or abs(left - columns[-1]) > tolerance:
                columns.append(left)
        local_x = None
        identity_word = None
        if expected:
            matches = [header for header in headers if header["text"].casefold() == expected]
            if len(matches) != 1:
                return unconfirmed_panel()
            # The heading sits over its stat labels. A missing neighboring label
            # column must never stretch a teammate's card to the edge of the image.
            for index, left in enumerate(columns):
                label_boxes = [a["bbox"] for a in anchors if abs(a["bbox"][0] - left) <= tolerance]
                right = max(b[2] + 4 * (b[3] - b[1]) for b in label_boxes)
                if index + 1 < len(columns):
                    right = min(right, columns[index + 1] - tolerance)
                owners = [h for h in headers if left - tolerance <= sum(h["bbox"][::2]) / 2 < right]
                if owners == matches:
                    if local_x is not None:
                        return unconfirmed_panel()
                    local_x = left
            if local_x is None:
                return unconfirmed_panel()
            identity_word = matches[0]
        elif len(columns) == 1 and not headers:
            local_x = columns[0]
        else:
            return unconfirmed_panel()

        evidence = {}
        result = {}
        if identity_word is not None:
            result["player_gamertag"] = player_gamertag
            evidence["player_gamertag"] = field_evidence(
                player_gamertag, method="winocr_player_identity",
                raw_text=identity_word["text"], bbox=identity_word["bbox"])
        local_anchors = [item for item in anchors if abs(item["bbox"][0] - local_x) <= tolerance]
        stats_top = min(item["bbox"][1] for item in local_anchors)
        stats_bottom = max(item["bbox"][3] for item in local_anchors)
        labels_right = max(item["bbox"][2] for item in local_anchors)
        column_right = min([left for left in columns if left > local_x + tolerance], default=img.width)
        if identity_word:
            header_center = sum(identity_word["bbox"][::2]) / 2
            column_left = max(0, round(local_x - tolerance))
            for header in headers:
                other_center = sum(header["bbox"][::2]) / 2
                if other_center > header_center:
                    column_right = min(column_right, round((header_center + other_center) / 2))
                elif other_center < header_center:
                    column_left = max(column_left, round((header_center + other_center) / 2))
            # Keep other postgame readers inside the same confirmed card, even
            # if a neighboring player's weapon label is the only one detected.
            estimated_right = round(max(labels_right, 2 * header_center - local_x) + tolerance)
            result["_player_panel"] = (column_left, min(column_right, estimated_right))
        value_edges = [word["bbox"][2] for word in words
                       if labels_right <= word["bbox"][0] < column_right
                       and stats_top - 10 <= word["bbox"][1] <= stats_bottom + 10
                       and (self._stat_value(word["text"], "loot_value_total") is not None
                            or self._stat_value(word["text"], "duration_seconds") is not None)]
        values_right = max(value_edges, default=column_right)
        # Clock icons have their own alignment. Locate the numeric edge using
        # other labelled stat rows in this player's column only.
        stat_edges = [word["bbox"][2] for item in local_anchors if item["field"] != "duration_seconds"
                      for word in item["tokens"][item["last"] + 1:]
                      if labels_right <= word["bbox"][0] < column_right
                      and self._stat_value(word["text"], item["field"]) is not None]
        value_edge = round(float(np.median(stat_edges))) if stat_edges else None
        for anchor in anchors:
            label_box = anchor["bbox"]
            if abs(label_box[0] - local_x) > tolerance:
                continue
            field = anchor["field"]
            right_labels = [item["bbox"][0] for item in anchors
                            if item["bbox"][0] > label_box[2]
                            and abs(item["bbox"][1] - label_box[1]) < label_box[3] - label_box[1]]
            next_column = min([column_right, *right_labels])
            value_words = []
            for token in anchor["tokens"][anchor["last"] + 1:]:
                if token["bbox"][0] >= next_column:
                    break
                if re.fullmatch(r"[-+−–—$¢\d,.:KkIilOQ]+", token["text"].strip()):
                    if value_words and token["bbox"][0] - value_words[-1]["bbox"][2] > (label_box[3] - label_box[1]) * 3:
                        break
                    value_words.append(token)
                    if field == "duration_seconds" and self._stat_value(
                            " ".join(word["text"] for word in value_words), field) is not None:
                        break
                elif value_words:
                    break
            raw_text = " ".join(token["text"] for token in value_words)
            value = self._stat_value(raw_text, field)
            method = "winocr_label_anchor"
            confidence = None
            row_height = label_box[3] - label_box[1]
            bbox = [label_box[2], max(0, label_box[1] - max(4, round(row_height * 0.5))),
                    min(next_column, img.width, round(label_box[0] + max(img.width * 0.4, (label_box[2] - label_box[0]) * 3))),
                    min(img.height, label_box[3] + max(4, round(row_height * 0.75)))]
            if value_words:
                bbox = [value_words[0]["bbox"][0], min(token["bbox"][1] for token in value_words),
                        value_words[-1]["bbox"][2], max(token["bbox"][3] for token in value_words)]
            if value is None and bbox[2] > bbox[0]:
                try:
                    context_bbox = [label_box[0], bbox[1],
                                    min(bbox[2], values_right + round(row_height * 0.75)), bbox[3]]
                    check = None
                    if value_edge is not None and field not in {"loot_value_total", "duration_seconds"}:
                        def check():
                            return self._read_aligned_stat(img, label_box, value_edge, column_right, field,
                                                           single_pass=True)
                    value, raw_text, method, confidence = self._read_numeric_crop(
                        img, bbox, field, context_bbox=context_bbox, single_digit_check=check)
                    if value is None and value_edge is not None and method != "ocr_value_crop_conflict":
                        repair = self._read_aligned_stat(img, label_box, value_edge, column_right, field)
                        if repair is not None:
                            agrees = True
                            if method == "ocr_preprocessing_conflict":
                                votes = [re.search(r"\b(\d)\s*\S?\s*$", self._fix_slashed_zero(part))
                                         for part in raw_text.split(" | ")]
                                agrees = any(vote and int(vote[1]) == repair[0] for vote in votes)
                            if agrees:
                                value, raw_text, bbox = repair
                                method = "tesseract_aligned_stat"
                                confidence = None
                    elif (value is None and value_edge is None and identity_word is not None
                          and method == "ocr_preprocessing_conflict"
                          and field in {"combatant_eliminations", "runner_eliminations", "crew_revives"}):
                        repair = self._confirm_partial_count(
                            img, label_box, min(next_column, result["_player_panel"][1]), field, raw_text)
                        if repair is not None:
                            value, raw_text, bbox = repair
                            method = "tesseract_partial_row_and_glyph"
                except Exception:
                    logger.debug("Anchored value unreadable for %s", field, exc_info=True)
            result[field] = value
            evidence[field] = field_evidence(value, method=method, confidence=confidence,
                                             raw_text=raw_text, bbox=bbox)

        if identity_word and value_edge is not None:
            panel_left, panel_right = result["_player_panel"]
            counts = {"combatant_eliminations", "runner_eliminations", "crew_revives"}
            missing = [a for a in local_anchors if a["field"] in counts and result[a["field"]] is None
                       and evidence[a["field"]]["method"] in {"winocr_anchor_crop", "tesseract_labelled_anchor_row"}
                       and not re.search(r"[1-9]", evidence[a["field"]]["raw_text"] or "")]
            if missing:
                references = [(key, entry) for key, entry in evidence.items()
                              if entry["method"] == "winocr_label_anchor" and entry["value"] is not None
                              and "0" in entry["raw_text"] and re.fullmatch(r"[0-9]+(?:,[0-9]{3})*", entry["raw_text"])
                              and panel_left <= entry["bbox"][0] < entry["bbox"][2] <= panel_right
                              and abs(entry["bbox"][2] - value_edge) <= (entry["bbox"][3] - entry["bbox"][1]) / 2]
                for anchor in missing if references else ():
                    field = anchor["field"]
                    isolated = self._aligned_stat_glyphs(img, anchor["bbox"], value_edge, panel_right, field)
                    if isolated is None:
                        continue
                    glyph, _, bbox = isolated
                    for key, entry in references:
                        match = _matching_printed_zero(img, glyph, entry)
                        if match is not None:
                            result[field] = 0
                            observed_text = evidence[field].get("raw_text")
                            evidence[field] = field_evidence(0, method="same_card_printed_zero",
                                                            raw_text=observed_text, bbox=bbox)
                            evidence[field].update(reference_field=key, reference_bbox=match,
                                                   reference_text=entry["raw_text"])
                            break

        # A complete outcome label is required; stat labels cannot declare a death.
        if outcomes:
            same_column = [item for item in outcomes
                           if local_x - tolerance <= (item[0]["bbox"][0] + item[0]["bbox"][2]) / 2
                           < column_right]
            if len(same_column) == 1:
                word, survived = same_column[0]
                result["survived"] = survived
                evidence["survived"] = field_evidence(survived, method="winocr_outcome_anchor",
                                                       raw_text=word["text"], bbox=word["bbox"])
        result["field_evidence"] = evidence
        return result, True

    def read_stats_tab(self, img: Image.Image, crew_size: str = None,
                       player_gamertag: str | None = None) -> dict:
        """Read labelled result fields and retain unknown values and source boxes."""
        fields = ["survived", "combatant_eliminations", "runner_eliminations",
                  "crew_revives", "loot_value_total", "duration_seconds",
                  "player_gamertag", "kills"]
        result = dict.fromkeys(fields)
        result["squad_members"] = []
        confidence = {}
        words = self._read_layout(img, refresh=True)
        anchored, has_anchors = self._stats_from_layout(img, words, player_gamertag)
        evidence = anchored.pop("field_evidence", {})
        result.update(anchored)

        if not has_anchors and not player_gamertag:
            # Legacy result screens remain readable, but each row must identify itself.
            row_regions = {
                "combatant_eliminations": (0.33, 0.615, 0.67, 0.660),
                "runner_eliminations": (0.33, 0.665, 0.67, 0.710),
                "crew_revives": (0.33, 0.715, 0.67, 0.760),
                "loot_value_total": (0.33, 0.765, 0.67, 0.810),
                "duration_seconds": self.regions["stats_run_time"],
            }
            for field, region in row_regions.items():
                bbox = [round(img.width * region[0]), round(img.height * region[1]),
                        round(img.width * region[2]), round(img.height * region[3])]
                crop = _preprocess_for_ocr(img.crop(tuple(bbox)))
                try:
                    text = _ocr_sync(crop)
                    method = "winocr_labelled_row"
                    if TESSERACT_AVAILABLE:
                        tess_text = _tesseract_text(crop, config="--psm 7").strip()
                        if tess_text:
                            text = self._fix_slashed_zero(tess_text)
                            method = "tesseract_labelled_row"
                    normalized = _normalized_label(text)
                    aliases = self.stat_labels.get(field, [])
                    if isinstance(aliases, str):
                        aliases = [aliases]
                    if any(_normalized_label(alias) in normalized for alias in aliases):
                        number = re.search(r"(\d{1,2}:\d{2}|[-+−–—]?[$¢]?\d[\d,]*(?:\.\d+)?[Kk]?)\s*$", text)
                        if number:
                            value = self._stat_value(number.group(1), field)
                            result[field] = value
                            evidence[field] = field_evidence(value, method=method, raw_text=text, bbox=bbox)
                except Exception:
                    logger.debug("Legacy labelled row unreadable for %s", field, exc_info=True)

            # Only a standalone outcome in the banner is eligible for this fallback.
            banner = (0.33, 0.53, 0.67, 0.615)
            banner_text = _ocr_sync(_preprocess_for_ocr(_crop_pil(img, banner)))
            success = bool(re.search(r"\bEXFILTRATED\b|\bEXIT SUCCESSFUL\b", banner_text.upper()))
            failure = bool(re.search(r"\bELIMINATED\b", banner_text.upper()))
            if success != failure:
                result["survived"] = success
                evidence["survived"] = field_evidence(success, method="winocr_outcome_banner", raw_text=banner_text,
                    bbox=[round(img.width * banner[0]), round(img.height * banner[1]),
                          round(img.width * banner[2]), round(img.height * banner[3])])

        combatant, runner = result["combatant_eliminations"], result["runner_eliminations"]
        if combatant is not None and runner is not None:
            result["kills"] = combatant + runner
            evidence["kills"] = field_evidence(result["kills"], method="sum_observed_eliminations")
        image_path = getattr(img, "filename", None)
        for field in fields:
            item = evidence.setdefault(field, field_evidence(result[field]))
            item["image_path"] = image_path
            if result[field] is not None:
                # This legacy quality score describes structural evidence, not an OCR probability.
                confidence[field] = item["confidence"] if item["confidence"] is not None else 0.85
        result["field_evidence"] = evidence
        result["_confidence"] = confidence
        return result

    def _read_labeled_fields(self, img, labels, *, text_fields=(), vocabularies=None, panel=None):
        """Associate explicit semantic labels with adjacent OCR values."""
        rows = _word_rows(self._read_layout(img, panel=panel))
        candidates = {field: [] for field in labels}
        vocabularies = vocabularies or {}
        for row_index, row in enumerate(rows):
            tokens = row["words"]
            for field, aliases in labels.items():
                matches = _phrase_matches(tokens, aliases)
                # Prefer the complete label when an alias is a prefix, such as Shell Name.
                matches.sort(key=lambda match: match["bbox"][2] - match["bbox"][0], reverse=True)
                selected = []
                for match in matches:
                    if any(match["bbox"][0] < prior["bbox"][2] and match["bbox"][2] > prior["bbox"][0]
                           for prior in selected):
                        continue
                    selected.append(match)
                    other_labels = [other["bbox"][0] for choices in labels.values()
                                    for other in _phrase_matches(tokens, choices)
                                    if other["bbox"][0] >= match["bbox"][2]]
                    right = min(other_labels, default=img.width)
                    value_words = [word for word in tokens[match["last"] + 1:] if word["bbox"][0] < right]
                    if not value_words:
                        height = match["bbox"][3] - match["bbox"][1]
                        below = [candidate for candidate in rows[row_index + 1:]
                                 if 0 < candidate["center_y"] - row["center_y"] <= max(20, height * 3)]
                        if below:
                            value_words = [word for word in below[0]["words"]
                                           if match["bbox"][0] - height <= word["bbox"][0] < right]
                    cluster = []
                    for word in value_words:
                        if cluster and word["bbox"][0] - cluster[-1]["bbox"][2] > max(20, (word["bbox"][3] - word["bbox"][1]) * 4):
                            break
                        cluster.append(word)
                    if not cluster:
                        continue
                    raw = " ".join(word["text"] for word in cluster).strip()
                    value = None
                    if field in vocabularies:
                        value = next((name for name in vocabularies[field]
                                      if _normalized_label(name) == _normalized_label(raw)), None)
                    elif field in text_fields:
                        cleaned = re.sub(r"^\(?[12]\)?\s+", "", raw).strip()
                        if 3 <= len(cleaned) <= 100 and re.search(r"[A-Za-z]", cleaned) and cleaned.casefold() not in {
                                "none", "empty", "no weapon", "unequipped"}:
                            value = cleaned
                    else:
                        numeric = next((word for word in cluster if any(char.isdigit() for char in word["text"])
                                        and self._stat_value(word["text"], field) is not None), None)
                        if numeric:
                            value = self._stat_value(numeric["text"], field)
                            cluster = [numeric]
                    if value is not None:
                        bbox = [min(word["bbox"][0] for word in cluster), min(word["bbox"][1] for word in cluster),
                                max(word["bbox"][2] for word in cluster), max(word["bbox"][3] for word in cluster)]
                        candidates[field].append((value, match["text"] + " " + raw, bbox))
        result = {field: None for field in labels}
        result["field_evidence"] = {}
        result["_confidence"] = {}
        for field, values in candidates.items():
            if len(values) == 1:
                value, raw, bbox = values[0]
                result[field] = value
                result["field_evidence"][field] = field_evidence(value, method="winocr_semantic_label",
                    raw_text=raw, image_path=getattr(img, "filename", None), bbox=bbox)
                result["_confidence"][field] = 0.8
            else:
                result["field_evidence"][field] = field_evidence(
                    method="ambiguous_labels" if values else "label_not_visible", image_path=getattr(img, "filename", None))
        return result

    def read_loadout_tab(self, img: Image.Image, *, panel=None) -> dict:
        """Read explicitly labelled weapon slots and settled wallet values."""
        labels = {
            "primary_weapon": ["Primary Weapon", "Weapon 1", "Slot 1"],
            "secondary_weapon": ["Secondary Weapon", "Weapon 2", "Slot 2"],
            "vault_value": ["Vault Value", "Wallet Balance", "Bullet Balance"],
        }
        labels = {field: self.profile.get("stat_labels", {}).get(field, aliases) for field, aliases in labels.items()}
        result = self._read_labeled_fields(img, labels, text_fields={"primary_weapon", "secondary_weapon"}, panel=panel)
        source = result["field_evidence"]["vault_value"]
        if (source.get("raw_text") or "").casefold().startswith("wallet balance"):
            rows = _word_rows(self._read_layout(img, panel=panel))
            summary_visible = any(_phrase_matches(row["words"], ["Report Summary"]) for row in rows)
            if not summary_visible:
                result["vault_value"] = None
                source.update(value=None, status="unknown", method="wallet_animation_unsettled")
                result["_confidence"].pop("vault_value", None)
        return result

    def read_report(self, img: Image.Image, player_gamertag: str | None = None) -> dict:
        """Run all postgame readers with one shared full-frame word layout."""
        stats = self.read_stats_tab(img, player_gamertag=player_gamertag)
        identity = stats.get("field_evidence", {}).get("player_gamertag", {})
        if identity.get("method") == "unconfirmed_player_panel":
            return merge_reads(stats)
        panel = stats.pop("_player_panel", None)
        return merge_reads(stats, self.read_loadout_tab(img, panel=panel), self.read_top_bar(img, panel=panel))

    def read_shell_name(self, img: Image.Image) -> dict:
        """Read a profile shell name attached to an explicit shell/class label."""
        return self._read_labeled_fields(img, {
            "shell_name": self.profile.get("stat_labels", {}).get("shell_name", ["Shell Name", "Runner Shell", "Shell", "Class"]),
        }, vocabularies={"shell_name": self.profile.get("shells", [])})

    def read_readyup(self, img: Image.Image) -> dict:
        """Read gamertag, loadout value, map, and crew from readyup screen.

        Returns dict with fields and "_confidence" sub-dict.
        """
        result = {
            "player_gamertag": None,
            "loadout_value": None,
            "map_name": None,
            "crew_size": None,
        }
        confidence = {}

        # Gamertag
        gt_crop = _crop_pil(img, self.regions["readyup_gamertag"])
        gt_processed = _preprocess_for_ocr(gt_crop)
        gt_text = _ocr_sync(gt_processed)
        result["player_gamertag"] = self._parse_gamertag(gt_text)
        if result["player_gamertag"]:
            confidence["player_gamertag"] = 0.8

        # Loadout value
        lv_crop = _crop_pil(img, self.regions["readyup_loadout"])
        lv_processed = _preprocess_for_ocr(lv_crop)
        lv_text = _ocr_sync(lv_processed)
        result["loadout_value"] = self._parse_number(lv_text)
        if result["loadout_value"] is not None:
            confidence["loadout_value"] = 0.75

        # Map + crew from bottom bar
        mc_crop = _crop_pil(img, self.regions["readyup_map_crew"])
        mc_processed = _preprocess_for_ocr(mc_crop)
        mc_text = _ocr_sync(mc_processed)
        logger.debug(f"Map/crew raw: '{mc_text}'")

        result["map_name"] = self._profile_map_name(mc_text)
        if result["map_name"]:
            confidence["map_name"] = 0.8

        # Crew size
        mc_upper = mc_text.upper()
        crews = [name for name in ("Trio", "Duo", "Solo") if re.search(r"\b" + name.upper() + r"\b", mc_upper)]
        if len(crews) == 1:
            result["crew_size"] = crews[0]
            confidence["crew_size"] = 0.85

        result["_confidence"] = confidence
        sources = {"player_gamertag": ("readyup_gamertag", gt_text),
                   "loadout_value": ("readyup_loadout", lv_text),
                   "map_name": ("readyup_map_crew", mc_text), "crew_size": ("readyup_map_crew", mc_text)}
        result["field_evidence"] = {field: self._region_evidence(
            img, result[field], self.regions[region], "winocr_readyup_text", text)
            for field, (region, text) in sources.items()}
        return result

    def read_top_bar(self, img: Image.Image, *, panel=None) -> dict:
        """Read labelled level/vault fields without confusing adjacent currencies."""
        labels = {
            "player_level": ["Player Level", "Season Level"],
            "vault_value": ["Vault Value", "Bullet Balance"],
        }
        labels = {field: self.profile.get("stat_labels", {}).get(field, aliases) for field, aliases in labels.items()}
        result = self._read_labeled_fields(img, labels, panel=panel)
        level = result["field_evidence"]["player_level"]
        if (level.get("raw_text") or "").casefold().startswith("season level"):
            # The progress body animates from an old level. Confirm its settled value
            # against the dedicated top-left pill before accepting it.
            text = _ocr_sync(_preprocess_for_ocr(_crop_pil(img, self.regions["top_level"])))
            confirmed = self._stat_value(text, "player_level")
            if confirmed != result["player_level"]:
                result["player_level"] = None
                level.update(value=None, status="unknown", method="level_animation_unsettled")
                result["_confidence"].pop("player_level", None)
        return result


# =============================================================================
# CLI Testing
# =============================================================================

def test_on_data(labels_path=None):
    """Use independent labels for accuracy evaluation; legacy DB exports stay drafts."""
    from .validate import validate_all
    import json
    report = validate_all(labels_path)
    print(json.dumps(report, indent=2, allow_nan=False))
    return report


if __name__ == "__main__":
    test_on_data()
