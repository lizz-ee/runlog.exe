"""
OCR detection for Marathon game state.

Small scan regions, cropped at the source by the Rust recorder:
  - OCR.HUD (top band)      — persistent timer/location → reliable late attach
  - OCR.DEPLOY (center)  — map name on deployment loading screen → START recording
  - OCR.ENDGAME (upper)  — //RUN_COMPLETE banner → log timestamp for stats extraction
  - OCR.LOBBY (bottom)   — PREPARE/READY_UP buttons → STOP recording / capture loadout

The recorder ships only these crops (~18% of the frame's pixels) over IPC for
detection, so no full-frame decode or crop happens on the hot path here.

Uses Windows.Media.Ocr via winocr (~16ms per call, hardware-accelerated).
EasyOCR is NOT used here — it stays in the alpha stats pipeline only.
"""

import re
import threading
import time

from PIL import Image

from ..game_profiles import get_game_profile

# -- Windows OCR (winocr) -----------------------------------------------------

try:
    from winocr import recognize_pil_sync as _legacy_winocr
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter
    _WINOCR_AVAILABLE = True
except ImportError:
    _WINOCR_AVAILABLE = False
    print("[ocr] WARNING: winocr not available — install it: pip install winocr")


_live_reader = threading.local()


def _winocr_sync(img: Image.Image, lang: str) -> dict:
    """Read live text and lines with one native recognizer per capture thread."""
    if getattr(_live_reader, "legacy", False):
        return _legacy_winocr(img, lang)
    try:
        if getattr(_live_reader, "language", None) != lang or _live_reader.engine is None:
            _live_reader.engine = OcrEngine.try_create_from_language(Language(lang))
            _live_reader.language = lang
            if _live_reader.engine is None:
                raise RuntimeError(f"Windows OCR language unavailable: {lang}")
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        with DataWriter() as writer:
            writer.write_bytes(rgba.tobytes())
            buffer = writer.detach_buffer()
        with SoftwareBitmap.create_copy_from_buffer(buffer, BitmapPixelFormat.RGBA8, *rgba.size) as bitmap:
            result = _live_reader.engine.recognize_async(bitmap).get()
            return {"text": result.text, "lines": [{"text": line.text} for line in result.lines]}
    except AttributeError:
        # Older WinRT projections may only expose the asynchronous interface.
        _live_reader.legacy = True
    except (OSError, RuntimeError):
        _live_reader.engine = None
    return _legacy_winocr(img, lang)

# Minimum crop width before OCR — ensures text is large enough to read reliably.
# At 1080p the lobby crop is ~650px wide; winocr struggles below ~800px.
_MIN_OCR_WIDTH = 800
_OCR_LOG_STATE: dict[str, tuple[str, float]] = {}
_OCR_LOG_CHANGE_INTERVAL = 5.0
_OCR_LOG_HEARTBEAT_INTERVAL = 60.0


def _log_ocr_text(label: str, text: str) -> None:
    """Keep OCR diagnostics useful without writing the same lobby line every second."""
    now = time.monotonic()
    previous = _OCR_LOG_STATE.get(label)
    should_log = (
        previous is None
        or (text != previous[0] and now - previous[1] >= _OCR_LOG_CHANGE_INTERVAL)
        or now - previous[1] >= _OCR_LOG_HEARTBEAT_INTERVAL
    )
    if should_log:
        print(f"[ocr] {label}: {text[:120]!r}")
        _OCR_LOG_STATE[label] = (text, now)


def _ocr_pil(img: Image.Image, label: str = "", *, keep_lines: bool = False) -> str:
    """Run Windows OCR on a PIL image. Returns uppercase text. Safe from any thread."""
    if not _WINOCR_AVAILABLE:
        return ""
    try:
        # Upscale small crops so text is large enough for Windows OCR
        w, h = img.size
        if w < _MIN_OCR_WIDTH:
            scale = _MIN_OCR_WIDTH / w
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        result = _winocr_sync(img, "en")
        text = (result.get("text") or "").upper().strip()
        if keep_lines:
            lines = [line["text"].upper().strip() for line in result.get("lines", [])
                     if isinstance(line, dict) and line.get("text")]
            if lines:
                text = "\n".join(lines)
        if text and label:
            _log_ocr_text(label, text)
        return text
    except Exception as e:
        print(f"[ocr] Error ({label}): {e}")
        return ""


# -- Scan regions (percentage of screen dimensions) ---------------------------
# Reference only on this side — the actual cropping happens in the Rust
# recorder. MUST stay in sync with OCR_REGIONS in backend/recorder/src/main.rs.

# OCR.DEPLOY — center screen, deployment loading screen (map name + coordinates)
DEPLOY_REGION = tuple(get_game_profile()["regions"]["deploy"])

# OCR.ENDGAME — upper center, //RUN_COMPLETE banner
ENDGAME_REGION = tuple(get_game_profile()["regions"]["endgame"])

# OCR.LOBBY — bottom center, PREPARE/READY_UP buttons
LOBBY_REGION = tuple(get_game_profile()["regions"]["lobby"])

# OCR.CREW — collapsed SOLO/DUOS/TRIOS selector above the RUN button.
CREW_REGION = tuple(get_game_profile()["regions"]["crew"])

# OCR.KILLFEED — upper left, "[Player] eliminated [Target]" feed
KILLFEED_REGION = tuple(get_game_profile()["regions"]["killfeed"])

# Known map names for deployment detection
MAP_NAMES = [name.upper() for name in get_game_profile()["maps"]]


def crew_size_from_text(text: str) -> int | None:
    """Return the unambiguous selected crew size from selector OCR.

    The expanded menu shows all three labels, so multiple matches are
    deliberately ignored. The collapsed selector shows only the active mode.
    """
    normalized = (text or "").upper()
    matches = set()
    if re.search(r"\bS[O0]L[O0]\b", normalized):
        matches.add(1)
    if re.search(r"\bDU[O0]S?\b", normalized):
        matches.add(2)
    if re.search(r"\bTRI[O0]S?\b", normalized):
        matches.add(3)
    return next(iter(matches)) if len(matches) == 1 else None


def detect_crew_size(img: "Image.Image | None") -> int | None:
    """Read SOLO/DUOS/TRIOS from the collapsed pre-run selector."""
    if img is None:
        return None
    try:
        return crew_size_from_text(_ocr_pil(img, "CREW"))
    except Exception as e:
        print(f"[ocr] Crew size error: {e}")
        return None


def detect_map_variant(img: "Image.Image | None") -> str | None:
    """Read the selected Dire Marsh contract variant from a full lobby frame.

    The contract chip is in the top-right and explicitly reads
    ``DIRE MARSH (NIGHT)`` for the night rotation. A plain ``DIRE MARSH`` chip
    is the day rotation. This is intentionally a one-shot pre-deploy probe,
    not part of the recurring hot OCR path.
    """
    if img is None:
        return None
    try:
        w, h = img.size
        contract = img.crop((
            int(w * 0.68),
            0,
            int(w * 0.99),
            int(h * 0.12),
        ))
        text = _ocr_pil(contract, "MAP_VARIANT")
        if "DIRE" not in text or "MARSH" not in text:
            return None
        return "Night" if "NIGHT" in text else "Day"
    except Exception as e:
        print(f"[ocr] Map variant error: {e}")
        return None


def detect_kill_feed(img: "Image.Image | None") -> list[str]:
    """Scan the kill feed crop for elimination lines.

    Returns the raw OCR lines containing an elimination ("X eliminated Y").
    Used during recording to log combat timestamps for Phase 2 — purely
    additive hints, so OCR misses are harmless.
    """
    if img is None:
        return []
    try:
        text = _ocr_pil(img, "", keep_lines=True)
        if not text or not re.search(r"\bELIMINATED\b", text):
            return []
        return [line.strip() for line in text.splitlines() if re.search(r".+\bELIMINATED\b.+", line)]
    except Exception as e:
        print(f"[ocr] Kill feed error: {e}")
        return []


def _matches_anchor(text: str, phrases: list[str]) -> bool:
    normalized = re.sub(r"[\s_/]+", " ", (text or "").upper()).strip()
    return any(
        re.search(r"\b" + re.escape(re.sub(r"[\s_/]+", " ", phrase.upper()).strip()) + r"\b", normalized)
        for phrase in phrases
    )


def _banner_text(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip()


def _banner_lines(text: str) -> set[str]:
    # Wide type can be segmented into separate OCR lines within one tight crop.
    return {_banner_text(line) for line in [*text.splitlines(), text] if line.strip()}


def outcome_from_text(text: str) -> str | None:
    """A result banner has its own line. A teammate's kill-feed sentence does not."""
    lines = _banner_lines(text or "")
    anchors = get_game_profile()["anchors"]
    matches = []
    for outcome, key in (("exfiltrated", "extracted"), ("eliminated", "eliminated")):
        for phrase in anchors.get(key, []):
            if _banner_text(phrase) in lines:
                matches.append(outcome)
                break
    return matches[0] if len(matches) == 1 else None


def _deployment_map(text: str, profile=None) -> str | None:
    profile = profile or get_game_profile()
    # The result banner also prints the map followed by "| RUN". WinOCR
    # frequently renders the separator as a capital I.
    outcomes = profile["anchors"].get("eliminated", []) + profile["anchors"].get("extracted", [])
    if _matches_anchor(text, outcomes) or re.search(r"(?:\|\s*|\bI\s+)RUN\b", text):
        return None
    maps = [name.upper() for name in profile["maps"]]
    matches = [name for name in maps if _matches_anchor(text, [name])]
    if not matches and _matches_anchor(text, ["COLONY"]) and _matches_anchor(text, ["RESTRICTED"]):
        # Some loading animations obscure the leading glyph. Require both
        # access labels before accepting the remainder of a multiword title.
        matches = [name for name in maps if " " in name and _matches_anchor(text, [name[1:]])]
    return matches[0] if len(matches) == 1 else None


def has_deployment_context(text: str, profile=None) -> bool:
    profile = profile or get_game_profile()
    contexts = profile["lifecycle_contexts"]
    labels = contexts.get("deployment", [])
    if sum(_matches_anchor(text, [label]) for label in labels) < 2:
        return False
    if _matches_anchor(text, profile["anchors"].get("complete", ["RUN COMPLETE"])):
        return False
    return sum(_matches_anchor(text, [label]) for label in contexts["report"]) < 2


def _deployment_detection(text: str, *, require_context=False, profile=None) -> dict | None:
    if not text:
        return None
    profile = profile or get_game_profile()
    if require_context and not has_deployment_context(text, profile):
        return None
    name = _deployment_map(text, profile)
    if not name:
        return None
    variant = ("Night" if "NIGHT" in text else "Day") if name == "DIRE MARSH" else None
    return {"type": "deploy", "map_name": name, "map_variant": variant,
            "is_ranked": "RANK" in text, "text": text}


def detect_full_frame_state(img: Image.Image) -> dict | None:
    """Conservative, position-independent fallback using one bounded Windows OCR pass."""
    if not _WINOCR_AVAILABLE:
        return None
    try:
        scale = min(1.0, 1920 / img.width, 1080 / img.height)
        preview = img if scale == 1 else img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.Resampling.LANCZOS)
        result = _winocr_sync(preview, "en")
        raw_lines = [line.get("text", "") for line in result.get("lines", []) if isinstance(line, dict)]
        if not any(raw_lines):
            raw_lines = (result.get("text") or "").splitlines()
        normalize = lambda text: re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip()
        lines = {normalize(line) for line in raw_lines if line.strip()}
        text = "\n".join(lines)
        profile = get_game_profile()
        anchors = profile["anchors"]
        contexts = profile["lifecycle_contexts"]

        def exact(key, defaults=()):
            return next((line for alias in anchors.get(key, defaults)
                         for line in lines if line == normalize(alias)), None)

        def context_count(group):
            return sum(_matches_anchor(text, [alias]) for alias in contexts[group])

        candidates = {}
        prepare = exact("prepare", ["PREPARE"])
        ready = exact("ready_up", ["READY UP", "READYUP"])
        if prepare and context_count("lobby") >= 2:
            candidates["prepare"] = prepare
        if ready and context_count("loadout") >= 1 and context_count("crew") >= 1:
            candidates["ready_up"] = ready
        complete = exact("complete", ["RUN COMPLETE"])
        if complete:
            candidates["endgame"] = complete
        for alias in anchors.get("in_run", []):
            # Explicit HUD words may carry a numeric prefix/suffix; a clock alone is insufficient.
            expression = r"(?:\d+(?: \d+)? )?" + re.escape(normalize(alias)) + r"(?: \d+(?: \d+)?)?"
            hit = next((line for line in lines if re.fullmatch(expression, line)), None)
            if hit:
                candidates["in_run"] = hit
        if context_count("report") >= 2:
            for state, key in (("exfiltrated", "extracted"), ("eliminated", "eliminated")):
                hit = exact(key)
                if hit:
                    candidates[state] = hit
        deployment = _deployment_detection("\n".join(raw_lines).upper(), require_context=True, profile=profile)
        if deployment:
            candidates["deploy"] = deployment["map_name"]
        if len(candidates) != 1:
            return None
        state, anchor = next(iter(candidates.items()))
        if state == "deploy":
            labels = [v for v in contexts["deployment"] if _matches_anchor(text, [v])]
            deployment.update(text=" ".join([anchor, *labels]), method="full_frame_anchor")
            return deployment
        # Retain the matched anchor only, rather than unrelated full-window OCR text.
        return {"type": state, "map_name": None, "text": anchor, "method": "full_frame_anchor"}
    except Exception as error:
        print(f"[ocr] Full-frame fallback unavailable: {error}")
        return None


def detect_game_state(regions: "dict[str, Image.Image]", scan_mode: str = "lobby") -> dict | None:
    """Scan ONE OCR region based on current state machine mode.

    regions: pre-cropped scan-region images from the recorder, keyed
    'lobby' | 'deploy' | 'endgame'. The deploy crop doubles as the
    postgame/center-screen region.

    scan_mode: 'lobby' | 'deploy' | 'endgame' | 'postgame'

    Returns a detection dict or None.
    """
    try:
        if scan_mode == "deploy":
            img = regions.get("deploy")
            text = _ocr_pil(img, "DEPLOY") if img else ""
            return _deployment_detection(text)

        if scan_mode == "postgame":
            img = regions.get("deploy")
            text = _ocr_pil(img, "POSTGAME", keep_lines=True) if img else ""
            if text:
                outcome = outcome_from_text(text)
                if outcome:
                    return {"type": outcome, "map_name": None, "text": text}
                return _deployment_detection(text, require_context=True)
            return None

        if scan_mode == "endgame":
            banner = regions.get("endgame")
            text = _ocr_pil(banner, "ENDGAME", keep_lines=True) if banner else ""
            # The wide title can be segmented into two lines by Windows OCR.
            # In either representation the banner is a standalone phrase.
            banner_lines = _banner_lines(text)
            aliases = get_game_profile()["anchors"].get("complete", ["RUN COMPLETE"])
            if any(_banner_text(alias) in banner_lines for alias in aliases):
                return {"type": "endgame", "map_name": None, "text": text}
            # RUN_COMPLETE banner is brief (~2s) and can be missed at the staged
            # sampling interval. Fall back to checking the center region for
            # ELIMINATED/EXFILTRATED directly.
            center = regions.get("deploy")
            text2 = _ocr_pil(center, "ENDGAME_CENTER", keep_lines=True) if center else ""
            if text2:
                outcome = outcome_from_text(text2)
                if outcome:
                    return {"type": outcome, "map_name": None, "text": text2}
            return None

        # 'lobby' — scan LOBBY region
        # The persistent top HUD is the authoritative late-attach signal. The
        # old center-screen phrases are transient and can leave an already
        # running match unrecorded for many minutes.
        hud = regions.get("hud")
        hud_text = _ocr_pil(hud, "HUD") if hud else ""
        if hud_text:
            has_run_timer = bool(
                re.search(r"\b(?:[0-2]?\d)\s*[:;]\s*[0-5]\d\b", hud_text)
            )
            has_run_hud_phrase = _matches_anchor(hud_text, get_game_profile()["anchors"].get("in_run", []))
            if has_run_timer or has_run_hud_phrase:
                return {"type": "in_run", "map_name": None, "text": hud_text}

        img = regions.get("lobby")
        text = _ocr_pil(img, "LOBBY", keep_lines=True) if img else ""
        if text:
            outcome = outcome_from_text(text)
            if outcome:
                return {"type": outcome, "map_name": None, "text": text}
            text = " ".join(text.split())
            # Late attach: RunLog may launch after the short deployment/map
            # title has already disappeared. These phrases are combat-HUD
            # signals, not lobby controls, and let capture begin for the
            # remainder of an already active run.
            if "RUNNER DOWN" in text or "MINUTES REMAIN" in text:
                return {"type": "in_run", "map_name": None, "text": text}
            if "DEPLOYING" in text:
                return {"type": "deploying", "map_name": None, "text": text}
            if "RUN" in text and "COMPLETE" not in text and "RUN TIME" not in text and "RUNNER" not in text:
                return {"type": "run", "map_name": None, "text": text}
            if "READY UP" in text or "READYUP" in text or "READY_UP" in text:
                return {"type": "ready_up", "map_name": None, "text": text}
            if "SELECT ZONE" in text or "SELECT_ZONE" in text or "SELECTZONE" in text:
                return {"type": "select_zone", "map_name": None, "text": text}
            if ("PREPARE" in text or "PREPAAE" in text or "PREPAQE" in text or "PREPAPE" in text) \
                    and "PREPARED" not in text:
                return {"type": "prepare", "map_name": None, "text": text}
            if "SEARCHING" in text:
                return {"type": "searching", "map_name": None, "text": text}

        # The previous run can finish after the short matchmaking controls
        # have left the screen. A map alone also appears in menus and reports.
        center = regions.get("deploy")
        if center is not None:
            return _deployment_detection(_ocr_pil(center, "LOBBY_DEPLOY"), require_context=True)
        return None

    except Exception as e:
        print(f"[ocr] Error: {e}")
        return None
