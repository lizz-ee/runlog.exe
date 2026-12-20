"""
Video Processor -- Two-phase analysis pipeline for Marathon run recordings.

Phase 1 (Stats, ~1-2 min):
  1. Use OCR screenshots (deploy, readyup, endgame, stats) + extracted end frames
  2. Three parallel CLI calls: loadout/identity, shell ID, spawn coordinates
  3. Sequential call for stats/death/loot from end frames
  4. Save run to database immediately -- stats appear in app fast

Phase 2 (Story + Clips, ~10 min):
  1. Send full video to CLI for narrative analysis (grade, summary, highlights)
  2. Update existing run with narrative data (never overwrites Phase 1 stats)
  3. Cut highlight clips from original recording using stream copy
"""

import base64
import glob as glob_mod
import json
import os
import shutil
import subprocess
import time
import threading
import math
import uuid
import hashlib
import re
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import settings
from . import ai_client
from . import cli_registry
from .processing_control import checkpoint, current_interrupt_guard
from .highlight_media import decode_modes, decode_options, run_media, sampling_info, video_playback_start, write_media

_save_run_lock = threading.RLock()


def _check_ffmpeg():
    """Log warning if ffmpeg/ffprobe are not on PATH."""
    if not shutil.which("ffprobe"):
        print("[video_processor] WARNING: ffprobe not found on PATH — video duration detection will fail")
    if not shutil.which("ffmpeg"):
        print("[video_processor] WARNING: ffmpeg not found on PATH — video processing will fail")

_check_ffmpeg()




def _run_claude_cli(cmd: list[str], timeout: int, label: str, *, child_guard=None) -> str:
    """Run Claude CLI with bounded time and complete stdout/stderr draining."""
    try:
        result = cli_registry.run_command(cmd, timeout=timeout, env=ai_client.cli_env(), child_guard=child_guard)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{label} timed out") from error
    output = result.stdout.decode("utf-8", errors="replace").strip()
    error_text = result.stderr.decode("utf-8", errors="replace").strip()
    if error_text:
        print(f"[processor cli stderr] {label}: {error_text[:500]}")
    if ai_client.is_auth_failure(output) or ai_client.is_auth_failure(error_text):
        raise RuntimeError(
            "Claude CLI is not authenticated. Go to SYS.CONFIG and click LOGIN, "
            "or run `claude auth login` in your terminal."
        )
    if result.returncode:
        detail = error_text or output or f"exit code {result.returncode}"
        raise RuntimeError(f"{label} failed: {detail[:500]}")
    return output


# -- Frame extraction settings (easy to tune) -------------------------------
# Cap extracted analysis-frame width at the long edge the Claude API downscales
# to anyway (~1568px): quality-neutral (the model sees the same pixels) but cuts
# the fps=5 end-frame upload flood that dominates CLI Phase-1 payload. The
# min(native, cap) in _frame_resolution still never upscales a smaller source.
FRAME_RESOLUTION_MAX = 1568
FRAME_DURATION_START = 90     # seconds from start (loading screen can be 0-90s depending on session spawn wait)
FRAME_FPS_START = 0.5         # deployment loading screen — static, 0.5fps is plenty (~45 frames)
FRAME_FPS_END = 5             # post-match tabs — flip fast, need higher fps


def _get_video_resolution(video_path: str) -> int | None:
    """Get video width in pixels using ffprobe."""
    try:
        probe = run_media(
            ['ffprobe', '-v', 'quiet', '-select_streams', 'v:0',
             '-show_entries', 'stream=width',
             '-of', 'csv=p=0', video_path],
            text=True, timeout=10,
        )
        return int(probe.stdout.strip())
    except Exception as e:
        print(f"[video_processor] Failed to get video resolution: {e}")
        return None


def _frame_resolution(video_path: str) -> int:
    """Determine frame extraction width: min(native, FRAME_RESOLUTION_MAX). Never
    upscales a smaller source; caps larger ones at the API's downscale long-edge."""
    native = _get_video_resolution(video_path)
    if native and native <= FRAME_RESOLUTION_MAX:
        print(f"[processor] Video is {native}px wide — extracting at native resolution")
        return native
    print(f"[processor] Video is {native or '?'}px wide — capping at {FRAME_RESOLUTION_MAX}px")
    return FRAME_RESOLUTION_MAX


# -- Phase 1 Call 2 prompt (end-of-run frames — stats, death, loot) -----------
# Call 1 prompt (loadout/identity) is inline in _analyze_with_screenshots()

PHASE1_CALL2_PROMPT = """You are analyzing end-of-run screenshots from a Marathon (Bungie 2026 extraction shooter) gameplay recording.

These images are from the LAST 30 SECONDS of the run. Look for:
- **//RUN_COMPLETE screen**: Appears at the end of every run. If the player was ELIMINATED, a "NEURAL LINK SEVERED" widget appears on the RIGHT side showing who killed them (gamertag#number), damage, and ALL damage contributors. If the player EXTRACTED, this widget is absent. Read EVERY contributor, do not skip any.
- **POST-MATCH REPORTS**: After a run ends, three report screens are shown. They are navigated via tabs in the TOP-RIGHT corner labeled "STATS", "PROGRESS", "LOADOUT". The ACTIVE screen is indicated by its tab being HIGHLIGHTED (bright/filled) in the top-right — the other tabs appear dimmed. The player clicks through them in order:
  1. **STATS** (tab highlighted in top-right): First screen. Shows "EXFILTRATED" or "ELIMINATED" status, player stats in columns (local player is CENTER column). Look for "Combatant Eliminations" (PvE), "Runner Eliminations" (PvP), "Crew Revives", "Inventory Value" (loot), "Run Time" (MM:SS). USE THESE EXACT NUMBERS.
  2. **PROGRESS REPORT** (tab highlighted in top-right): Second screen. Title "PROGRESS REPORT" at top-left. Shows "SEASON LEVEL" label with an XP progress bar below it.
     **ANIMATION WARNING**: Like the LOADOUT REPORT, the PROGRESS REPORT animates in. The season level starts at the PRE-RUN value and ticks up if the player leveled up. The number shown mid-animation is STALE.
     **CROSS-REFERENCE**: The TOP-LEFT pill on the screen always shows the correct post-run season level (green circular icon + number, e.g. 34). This is ALWAYS the final value. Use the TOP-LEFT pill as ground truth for player level, not the animated "SEASON LEVEL" number in the body of the report.
  3. **LOADOUT REPORT** (tab highlighted in top-right): Third screen. Title "LOADOUT REPORT" at top-left. Shows weapons extracted with mod slots, backpack grid on the right, and "Wallet Balance:" in bright green text at the bottom-left.
     **ANIMATION WARNING**: The LOADOUT REPORT (and PROGRESS REPORT) animate in their data over 1-2 seconds. When first opened, values are STALE (from before the run). Items tick in one by one, and ONLY when "Report Summary" appears at the bottom of the left column (with "Exfil Successful" or similar) are the numbers FINAL. If "Report Summary" is NOT visible, the Wallet Balance is STALE — do NOT use it.
     **CROSS-REFERENCE**: The TOP BAR of the screen always shows a pill with the player's vault value (e.g. the gear icon + "66,149"). This top bar value is ALWAYS the final/correct value. Use it as ground truth. The Wallet Balance at the bottom should MATCH the top bar value — if it doesn't, the animation hasn't finished and you should use the TOP BAR value instead.

The STATS screen is GROUND TRUTH — use its exact numbers. Do NOT estimate from gameplay.

Return ONLY valid JSON:
{
  "survived": true if "EXFILTRATED" or "Exit Successful", false if "ELIMINATED" or died, or null if unclear,
  "kills": total from STATS tab (Combatant + Runner Eliminations) or null if not visible,
  "combatant_eliminations": exact number from STATS tab "Combatant Eliminations" or null,
  "runner_eliminations": exact number from STATS tab "Runner Eliminations" or null,
  "deaths": 0 if EXFILTRATED, 1 if died, or null if unclear,
  "crew_revives": exact number from STATS tab "Crew Revives" or null,
  "duration_seconds": convert STATS tab "Run Time" MM:SS to total seconds or null,
  "loot_value_total": "Inventory Value" from STATS or null. NEVER zero for survived runs. Check LOADOUT REPORT "Wallet Balance" gain if STATS not found.,
  "primary_weapon": "weapon name from LOADOUT REPORT" or null,
  "secondary_weapon": "weapon name from LOADOUT REPORT" or null,
  "killed_by": "exact gamertag#number of finisher from death screen" or null,
  "killed_by_weapon": "weapon from death screen" or null,
  "killed_by_damage": finisher's damage number from death screen or null,
  "damage_contributors": [{"name": "gamertag", "damage": number, "finished": true/false}] or null — list ALL players/enemies from the death screen. The finisher has "finished": true. Include EVERY entry, even UESC Recruits or AI enemies.,
  "player_gamertag": "local player's gamertag from STATS tab (CENTER column)" or null,
  "squad_members": ["all", "squad", "gamertags", "from STATS tab columns"] or null — include ALL members shown,
  "player_level": season level from the TOP-LEFT pill on screen (green circular icon + number, always correct). Do NOT use the animated "SEASON LEVEL" number in the PROGRESS REPORT body — it may be mid-animation and stale. The top-left pill is ground truth. Or null,
  "vault_value": vault value from the TOP BAR pill (gear icon + number, always correct) or from "Wallet Balance" at bottom of LOADOUT REPORT ONLY if "Report Summary" is visible. Top bar is ground truth — if Wallet Balance differs from top bar, use the top bar value. Or null,
  "stats_tab_found": true if you found the STATS tab with kill/loot numbers,
  "stats_tab_needs_more_frames": true if stats tab is visible but too blurry/fast to read — request higher fps,
  "loadout_tab_found": true if you found the LOADOUT REPORT with weapons/wallet
}

IMPORTANT: Return null for ANY field you cannot confidently read. Do NOT guess or default to 0. null means "not found" — 0 means "the STATS tab explicitly showed 0". These are different.

FONT NOTE: Marathon uses a slashed-zero font where the digit 0 has a diagonal line through it. Do NOT misread 0 as 8. If a digit looks like it could be 0 or 8, it is almost certainly 0 (slashed zero). Pay extra attention to damage numbers.

Return ONLY valid JSON, no markdown fences, no explanation."""


# -- Phase 2 prompt (narrative only, for video) -----------------------------

PHASE2_PROMPT = """You are analyzing a recorded Marathon (Bungie 2026 extraction shooter) gameplay run.

The run's stats (kills, loot, survival, killed_by) have ALREADY been extracted by Phase 1. Do NOT extract or return any stats. Phase 2 is ONLY for narrative analysis.

You MUST complete three steps IN ORDER. Do all three before outputting the final JSON.

=== STEP 1: SCENE INVENTORY ===

Go through every frame and classify the video into segments. For each ~10-second window, write one line:

  [TIMESTAMP_START - TIMESTAMP_END] CATEGORY — brief note

Categories:
  IDLE — player walking, running, looting containers, no enemies visible, no combat
  COMBAT — active firefight, enemies visible on screen, shots being fired, hit markers, damage effects
  MENU — inventory screen, loadout screen, map screen (NEVER clip these)
  DEATH — NEURAL LINK SEVERED screen, black screen with killer info
  EXTRACTION — MATTER TRANSFER IN countdown, player glowing/phasing out
  POSTGAME — //RUN_COMPLETE banner, stats/progress/loadout report screens
  LOADING — solid color screens, deployment loading

Output this full timeline before moving to Step 2.

=== STEP 2: EVENT IDENTIFICATION ===

Now review ONLY the segments you marked as COMBAT, DEATH, or EXTRACTION. For each one, answer:

  [TIMESTAMP] EVENT TYPE — What happened? Who was involved?
  - Is the player dealing damage (hit markers, crosshair flash) or taking damage (red vignette, health bar dropping)?
  - Kill feed: any "[Name] eliminated [Name]" messages? Runner names have # tags (e.g. runner#0001). UESC names are NPCs.
  - Does the player kill a RUNNER (human, name with #)? → pvp_kill
  - Does the player die (NEURAL LINK SEVERED screen)? → death
  - Does the player revive a teammate (approach downed mate + revive animation)? → revive
  - Does the player nearly die but survive (critical health, red screen)? → close_call
  - Is this the extraction sequence (MATTER TRANSFER IN countdown)? → extraction
  - Is this just PvE combat with no notable outcome? → combat
  - Purple/gold rarity item pickup? → loot

Cross-check against Phase 1 stats: if Phase 1 says N runner kills, you must find exactly N pvp_kill events. If you cannot find one, say so — do NOT fabricate.

Output this event list before moving to Step 3.

=== STEP 3: FINAL OUTPUT ===

Using ONLY the events identified in Step 2, produce the final JSON. Every highlight MUST reference an event from Step 2 — you cannot add highlights for timestamps you classified as IDLE or MENU in Step 1.

MARATHON HUD GUIDE — use these visual cues to identify events:
- **TIMER**: Top-left corner, red pill showing remaining time (e.g. "1:56", "20:07"). Counts down.
- **COMPASS**: Top-center bar with cardinal directions (N, NE, E, etc.) and location name below.
- **SQUAD LIST**: Left side, vertical list of squad member gamertags with shell icons.
- **HEALTH BAR**: Bottom-left, horizontal bar. Green = healthy. When critically low, screen edges flash red.
- **WEAPON HUD**: Bottom-center, weapon icon + ammo count. Three ability icons (F, G, V).
- **CROSSHAIR**: Center screen. WHITE FLASH = dealing damage (hit markers). Red X = headshot.
- **KILL FEED**: Top-left area near timer. "[PlayerName] eliminated [TargetName]". Runner names have #numbers. UESC names are NPCs.
- **DAMAGE VIGNETTE**: Red overlay on screen edges when taking damage.
- **DEATH SCREEN**: Full black screen, "NEURAL LINK SEVERED" text, killer info widget on right.
- **//RUN_COMPLETE**: Bright yellow/green banner on black background.
- **EXTRACTION UI**: "MATTER TRANSFER IN" + countdown timer, player glowing/phasing.
- **INVENTORY SCREEN**: Full-screen menu with weapons, backpack. NEVER clip this.

Return ONLY valid JSON (no markdown fences):
{
  "grade": "S, A, B, C, D, or F",
  "summary": "Narrative story in second person (you). Scale: F/D or <3min = 1-2 sentences; C or 3-5min = 1 short paragraph; B or 5-10min = 1-2 paragraphs; A/S or 10+min = 2-4 paragraphs. Sports commentator recap style — the drop, key fights, turning points, how it ended.",
  "highlights": [
    {
      "timestamp_seconds": number,
      "duration_seconds": number,
      "type": "pvp_kill" or "combat" or "death" or "revive" or "close_call" or "extraction" or "loot" or "funny",
      "description": "What is ON SCREEN at this timestamp — be specific about what you see"
    }
  ]
}

GRADING CRITERIA — Marathon is an EXTRACTION shooter. Survival and loot matter MORE than kills.
Weight: Survival (35%) > Runner Kills (25%) > Loot (15%) > Revives (10%) > PvE Kills (5%) > Base (10%)
- S: Extracted with high loot ($3k+), runner kills, long run (10+ min), clean execution. OR exceptional loot ($5k+) even without kills.
- A: Extracted with good loot ($1k+), some kills, solid play. OR survived a long dangerous run (10+ min) with good loot.
- B: Extracted with modest loot, or died mid-run but put up a real fight — runner kills, extended combat.
- C: Extracted quickly with minimal loot and no kills. OR died in an average firefight.
- D: Died relatively quickly with little to show — few kills, low loot, short run (<3 min).
- F: Died almost immediately (<1 min), no kills, no loot.

HIGHLIGHT RULES:

PRIORITY: pvp_kill > death > revive > close_call > extraction > combat > loot > funny.

MANDATORY — ALWAYS include if they happened:
- Every PVP KILL (runner kill) — NEVER skip one
- The DEATH moment — if the player died
- Every REVIVE — if the player revived a teammate
- The EXTRACTION — if the player extracted

After mandatory clips, include all other notable combat moments, close calls, and loot finds.

CLIP TYPES:
- "pvp_kill": Player kills a RUNNER (human, name with #). Capture the FULL ENCOUNTER from first shots through the kill. Combine multi-kills within 20s into one clip.
- "death": FULL encounter leading to death — from first contact through NEURAL LINK SEVERED.
- "revive": Approach to downed teammate + full revive animation.
- "close_call": Player nearly dies but survives — critical health visible. If death follows shortly, it's a "death" clip instead.
- "extraction": MATTER TRANSFER IN countdown and escape.
- "combat": Extended firefight with enemies VISIBLE and shots being fired. Walking/running with no enemies is NOT combat.
- "loot": ONLY purple/gold rarity item pickups or locked crate openings.
- "funny": Unusual or unexpected events.

TIMESTAMP RULES:
- Encounter clips (pvp_kill, death, close_call, combat): timestamp = when the ENCOUNTER BEGINS (first shots/contact).
- Moment clips (extraction, loot, funny): timestamp = exact moment. System adds 3s lead-up.

DURATION (short and punchy):
- pvp_kill: 8-15s, MAX 20s
- death: 8-15s, MAX 20s
- revive: 6-10s, MAX 15s
- close_call: 8-15s, MAX 20s
- combat: 10-20s, MAX 25s
- extraction: 10-15s, MAX 20s
- loot: 5-8s, MAX 10s
- funny: 5-12s, MAX 15s

NEVER CLIP: menus, stats screens, traversal with no enemies, solid color screens, common item pickups.
SPACING: Clips must be 30+ seconds apart. Combine or pick the better one if closer.
OVERLAPPING: One fight = one clip, typed by how it ends (combat→kill = pvp_kill, combat→death = death).

Return ONLY valid JSON, no markdown fences, no explanation."""



# -- Helpers ----------------------------------------------------------------


def _extract_json(text: str) -> dict:
    """Extract JSON from Sonnet response, handling extra text robustly.

    Scans for ALL balanced JSON objects in the text and returns the best match
    (one containing expected keys like 'grade', 'survived', 'kills').
    Handles chain-of-thought output where JSON appears mid-stream with commentary after.
    """
    text = text.strip()

    # Strip markdown fences
    if "```" in text:
        import re
        fence_match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
        if fence_match:
            text = fence_match.group(1).strip()

    candidates = []
    decoder = json.JSONDecoder()
    position = 0
    while position < len(text):
        start = text.find('{', position)
        if start < 0:
            break
        try:
            value, length = decoder.raw_decode(text[start:])
            if isinstance(value, dict):
                candidates.append(value)
            position = start + length
        except json.JSONDecodeError:
            position = start + 1

    if not candidates:
        raise ValueError(f"No JSON object found in response: {text[:200]}")

    # Prefer the object with the most expected keys
    expected_keys = {'grade', 'summary', 'highlights', 'survived', 'kills',
                     'combatant_eliminations', 'runner_eliminations', 'shell_name',
                     'map_name', 'spawn_coordinates', 'primary_weapon'}

    best = max(candidates, key=lambda obj: len(set(obj.keys()) & expected_keys))
    return best


def _get_video_duration(video_path: str) -> float | None:
    """Get video duration in seconds using ffprobe."""
    try:
        probe = run_media(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration',
             '-of', 'csv=p=0', video_path],
            text=True, timeout=10,
        )
        return float(probe.stdout.strip())
    except Exception as e:
        print(f"[video_processor] Failed to get video duration: {e}")
        return None


def _sidecar_audio_path(recording_path: str) -> str:
    return os.path.splitext(recording_path)[0] + "_audio.wav"


def _phase2_stats_fingerprint(run) -> str:
    """Identify the accepted evidence that a generated report describes."""
    fields = ("game_id", "map_name", "map_variant", "runner_id", "survived", "kills",
              "combatant_eliminations", "runner_eliminations", "deaths", "crew_revives",
              "duration_seconds", "loot_value_total", "primary_weapon", "secondary_weapon",
              "killed_by", "killed_by_weapon", "killed_by_damage", "damage_contributors",
              "squad_members", "squad_size", "player_gamertag", "player_level", "is_ranked")
    accepted = {field: getattr(run, field, None) for field in fields}
    return hashlib.sha256(json.dumps(accepted, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()


def _has_audio_stream(video_path: str) -> bool:
    try:
        probe = run_media(
            ['ffprobe', '-v', 'quiet', '-select_streams', 'a:0',
             '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', video_path],
            text=True, timeout=10,
        )
        return probe.returncode == 0 and "audio" in probe.stdout.lower()
    except Exception:
        return False


_audio_mux_lock = threading.Lock()


def _mux_sidecar_audio(recording_path: str, audio_source_path: str | None = None,
                       output_path: str | None = None, preserve_audio: bool = False) -> bool:
    """Mux sidecar WAV into the MP4 with video stream copy.

    Align the WAV's first sample to the canonical video acquisition clock.
    The WAV is retained as evidence; replacement is atomic after verification.
    """
    audio_path = audio_source_path or _sidecar_audio_path(recording_path)
    from .recording_media import AudioFinalizationPending, _run_ffmpeg
    if os.path.exists(audio_path + ".recording"):
        raise AudioFinalizationPending("Waiting for game audio to finish saving")
    if not os.path.exists(recording_path) or not os.path.exists(audio_path):
        return False
    if _has_audio_stream(recording_path) and output_path is None:
        return True

    source_duration = _get_video_duration(recording_path)
    if not source_duration or source_duration <= 0:
        return False

    offset = 0.0
    timing_path = audio_path + ".timing.json"
    try:
        if os.path.exists(timing_path):
            with open(timing_path, encoding="utf-8") as timing_file:
                timing = json.load(timing_file)
            offset = float(timing["first_sample_at"]) - float(timing["video_started_at"])
            if not math.isfinite(offset):
                raise ValueError("Audio capture clock is invalid")
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"[audio] Cannot align capture timing: {error}")
        return False
    audio_filter = (
        f"adelay={offset * 1000:.6f}:all=1" if offset >= 0 else
        f"atrim=start={-offset:.6f},asetpts=PTS-STARTPTS"
    ) + f",apad=whole_dur={source_duration:.6f}"
    destination = output_path or recording_path
    tmp_path = os.path.splitext(destination)[0] + f"_muxing_{uuid.uuid4().hex}.mp4"
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-i', recording_path,
        '-i', audio_path,
        '-map', '0:v:0',
        '-map', '1:a:0',
        '-c:v', 'copy',
        '-c:a', 'aac',
        '-b:a', '192k',
        '-af', audio_filter,
        '-t', str(source_duration),
        '-movflags', '+faststart',
        tmp_path,
    ]
    try:
        with _audio_mux_lock:
            if os.path.exists(audio_path + ".recording"):
                raise AudioFinalizationPending("Waiting for game audio to finish saving")
            _run_ffmpeg(cmd, max(300, min(21600, source_duration * 2)))
            output_duration = _get_video_duration(tmp_path) if os.path.exists(tmp_path) else 0
            if (
                source_duration and output_duration
                and abs(source_duration - output_duration) <= 0.25
                and os.path.getsize(tmp_path) > 0 and _has_audio_stream(tmp_path)
            ):
                os.replace(tmp_path, destination)
                print(f"[audio] Attached clock-aligned audio to {os.path.basename(destination)}")
                if not preserve_audio:
                    try:
                        os.remove(audio_path)
                    except OSError as error:
                        print(f"[audio] Sidecar cleanup failed: {error}")
                return True
    except AudioFinalizationPending:
        raise
    except Exception as e:
        print(f"[audio] Mux error: {e}")
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    return False


def _prepare_recording_media(recording_path: str) -> str:
    """Create review footage before analysis, preserving source MP4s and WAV."""
    from .recording_media import normalize_recording_segments, require_closed_audio, remember_review_path
    canonical = os.path.abspath(recording_path)
    require_closed_audio(canonical)
    review = normalize_recording_segments(canonical)
    audio = _sidecar_audio_path(canonical)
    audio_usable = True
    timing_path = audio + ".timing.json"
    try:
        if os.path.isfile(timing_path) and os.path.getsize(timing_path) <= 65536:
            with open(timing_path, encoding="utf-8") as timing_file:
                timing = json.load(timing_file)
            if isinstance(timing, dict) and timing.get("recovered") and timing.get("usable_for_mux") is False:
                audio_usable = False
                print("[audio] Recovered WAV retained without embedding: " + str(timing.get("error") or "Synchronization clock unavailable"))
    except (OSError, ValueError):
        pass
    if audio_usable and os.path.isfile(audio) and os.path.getsize(audio) > 44 and not _has_audio_stream(review):
        destination = review
        if os.path.normcase(review) == os.path.normcase(canonical):
            destination = os.path.splitext(canonical)[0] + "_complete.mp4"
            index = 1
            while os.path.exists(destination):
                destination = os.path.splitext(canonical)[0] + f"_complete_{index}.mp4"
                index += 1
        if not _mux_sidecar_audio(review, audio_source_path=audio, output_path=destination, preserve_audio=True):
            raise RuntimeError("Audio could not be safely attached to the recording")
        review = destination
        remember_review_path(canonical, review)
    if os.path.normcase(review) != os.path.normcase(canonical):
        # Hints already use the canonical acquisition clock, which the joined
        # video preserves. Keep them available to both CLI and API samplers.
        for suffix in (".events", ".endgame"):
            source = canonical + suffix
            if os.path.isfile(source):
                shutil.copy2(source, review + suffix)
    return review


# -- Frame extraction -------------------------------------------------------

def _extract_frame_batch(command: list[str], timeout: float):
    """Keep partial JPEGs private and retry only this FFmpeg batch after a match."""
    destination = Path(command[-1])
    pattern = destination.name.replace("%04d", "[0-9]*")
    with TemporaryDirectory(prefix=".runlog-frame-batch-", dir=destination.parent) as private:
        staging = Path(private)

        def discard_partial():
            for image in staging.glob(pattern):
                image.unlink()

        result = run_media([*command[:-1], str(staging / destination.name)],
                           timeout=timeout, text=True, on_interrupted=discard_partial)
        if result.returncode == 0:
            checkpoint()
            # An adaptive retry may replace a larger previous window. Its old
            # tail must not leak into the next analyzer input.
            images = list(staging.glob(pattern))
            names = {image.name for image in images}
            for image in images:
                os.replace(image, destination.parent / image.name)
            for stale in destination.parent.glob(pattern):
                if stale.name not in names:
                    stale.unlink()
        return result


def extract_key_frames(video_path: str, frames_dir: str, video_duration: float) -> str:
    """Extract key frames from start and end of video for Phase 1 analysis.

    Start window: first FRAME_DURATION_START seconds at FRAME_FPS_START -- deployment loading screen
    End window: last 30s at FRAME_FPS_END -- STATS, PROGRESS, LOADOUT tabs
    Resolution: native (never upscale)
    """
    os.makedirs(frames_dir, exist_ok=True)
    res = _frame_resolution(video_path)

    # Start frames: first 60s at 0.5fps (~30 frames, just need the loading screen)
    # -ss BEFORE -i = fast input seeking (doesn't decode everything before the seek point)
    start_cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', '0',
        '-i', video_path,
        '-t', str(FRAME_DURATION_START),
        '-vf', f'scale={res}:-2,fps={FRAME_FPS_START}',
        '-q:v', '3',
        os.path.join(frames_dir, 'start_%04d.jpg'),
    ]
    result = _extract_frame_batch(start_cmd, timeout=180)
    if result.returncode != 0:
        raise RuntimeError(f"Start frame extraction failed: {result.stderr[:200]}")

    # End frames: last 30s (higher fps — tabs flip fast)
    # -ss BEFORE -i for fast seeking
    end_start = max(0, video_duration - 30)
    end_cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', str(end_start),
        '-i', video_path,
        '-t', '30',
        '-vf', f'scale={res}:-2,fps={FRAME_FPS_END}',
        '-q:v', '3',
        os.path.join(frames_dir, 'end_%04d.jpg'),
    ]
    result = _extract_frame_batch(end_cmd, timeout=180)
    if result.returncode != 0:
        raise RuntimeError(f"End frame extraction failed: {result.stderr[:200]}")

    start_count = len(glob_mod.glob(os.path.join(frames_dir, 'start_*.jpg')))
    end_count = len(glob_mod.glob(os.path.join(frames_dir, 'end_*.jpg')))
    print(f"[processor] Extracted frames: {start_count} start + {end_count} end")

    if start_count == 0 and end_count == 0:
        raise RuntimeError("No frames extracted")

    return frames_dir


def _get_frame_paths(frames_dir: str) -> list[str]:
    """Get sorted list of all frame paths (start frames first, then end frames)."""
    start_frames = sorted(glob_mod.glob(os.path.join(frames_dir, 'start_*.jpg')))
    end_frames = sorted(glob_mod.glob(os.path.join(frames_dir, 'end_*.jpg')))
    return start_frames + end_frames


# -- Phase 1 analysis (frames -> stats) ------------------------------------

def _validate_phase1(analysis: dict, *, origin: str = "cloud") -> dict:
    from .alpha.contracts import validate_extraction
    from .game_profiles import get_game_profile
    if not isinstance(analysis, dict) or analysis.get("error"):
        raise ValueError(analysis.get("error", "Extraction response must be an object")
                         if isinstance(analysis, dict) else "Extraction response must be an object")
    return validate_extraction(analysis, profile=get_game_profile(), origin=origin)


def _analyze_frames_with_api(frame_paths: list[str], prompt: str) -> dict:
    """Send frame images to Sonnet API as base64 image blocks."""
    print(f"[processor] Sending {len(frame_paths)} frames to Sonnet API...")
    from .alpha.contracts import ExtractionResponse
    result = ai_client.run_api_prompt(
        prompt,
        images=frame_paths,
        model=ai_client.get_model_config("capture")["api"],
        max_tokens=4096,
        response_schema=ExtractionResponse,
    )
    return _validate_phase1(_extract_json(result))


def _analyze_frames_with_cli(frame_paths: list[str], prompt: str) -> dict:
    """Send frame images to Claude CLI for analysis (fallback when no API key)."""
    claude_bin = ai_client.find_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    abs_paths = [os.path.abspath(p).replace("\\", "/") for p in frame_paths]
    image_list = "\n".join(f"- {p}" for p in abs_paths)
    full_prompt = f"""You have {len(frame_paths)} Marathon gameplay screenshot images to analyze. Use your Read tool to view each of these image files:

{image_list}

Read ALL of these images, then analyze them and follow these instructions:

{prompt}"""

    # Give CLI access to the frames directory
    frames_dir = os.path.dirname(abs_paths[0]) if abs_paths else "."
    cmd = [claude_bin, "-p", full_prompt, "--model", ai_client.get_model_config("capture")["cli"],
           "--dangerously-skip-permissions", "--add-dir", frames_dir]

    print(f"[processor] Sending {len(frame_paths)} frames to CLI...")
    output = _run_claude_cli(cmd, timeout=600, label="CLI Phase 1")
    if not output:
        raise RuntimeError("CLI returned no output for Phase 1")

    return _validate_phase1(_extract_json(output))


def _maybe_downscale_for_cli(paths, dest_dir, max_edge=1568):
    """If dest_dir is set (cli_downscale_uploads is on), write <=max_edge JPEG
    copies of `paths` into dest_dir and return those paths; otherwise return the
    originals unchanged (the default). The Claude API downscales images past
    ~1568px anyway, so when on this only trims upload bandwidth. Fail-soft per
    image — keeps the original on any error. Off by default because these
    screenshots feed accuracy-critical Phase-1 stat reads."""
    if not dest_dir:
        return paths
    out = []
    for p in paths:
        checkpoint()
        try:
            from PIL import Image
            with Image.open(p) as im:
                w, h = im.size
                if max(w, h) <= max_edge:
                    out.append(p)
                    continue
                scale = max_edge / float(max(w, h))
                im = im.convert("RGB").resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.Resampling.LANCZOS,
                )
                dst = os.path.join(dest_dir, os.path.basename(p))
                im.save(dst, format="JPEG", quality=90)
                out.append(os.path.abspath(dst).replace("\\", "/"))
        except Exception:
            out.append(p)
    return out


def _analyze_with_screenshots(deploy_jpg: str, readyup_jpg: str, frames_dir: str) -> dict:
    """New Phase 1: two focused CLI calls using screenshots + end frames.

    Call 1: deploy.jpg + readyup.jpg + readyup_loadout.jpg + shell references → map, coords, shell, loadout
    Call 2: end frames → stats, death, loot
    Merges results into one analysis dict.
    """
    with ExitStack() as cleanup:
        cli_dir = None
        try:
            from .api.settings_api import get_config_value
            if get_config_value("cli_downscale_uploads"):
                cli_dir = cleanup.enter_context(TemporaryDirectory(prefix="runlog_cli_"))
        except Exception:
            pass
        return _analyze_screenshot_batches(deploy_jpg, readyup_jpg, frames_dir, cli_dir)


def _analyze_screenshot_batches(deploy_jpg, readyup_jpg, frames_dir, cli_dir):
    from .config import _DATA_DIR
    claude_bin = ai_client.find_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    analysis = {}
    screenshot_dir = os.path.dirname(deploy_jpg)
    model = ai_client.get_model_config("capture")["cli"]

    # =========================================================================
    # Phase 1: Three parallel calls (1A, 2A, 3A)
    # =========================================================================

    def _run_cli_call(prompt, work_dir, label, child_guard):
        """Run a CLI call and return parsed JSON or empty dict."""
        cmd = [claude_bin, "-p", prompt, "--model", model,
               "--dangerously-skip-permissions", "--add-dir", work_dir]
        try:
            text = _run_claude_cli(cmd, timeout=120, label=label, child_guard=child_guard)
            if text:
                result = _validate_phase1(_extract_json(text))
                print(f"[processor] {label}: {result}")
                return result
        except cli_registry.Interrupted:
            raise
        except Exception as e:
            print(f"[processor] {label} failed: {e}")
        return {}

    # --- Call 1A: Loadout & Identity ---
    imgs_1a = []
    for phase in ['readyup', 'run', 'deploying']:
        full = os.path.join(screenshot_dir, f"{phase}.jpg")
        crop = os.path.join(screenshot_dir, f"{phase}_crop.jpg")
        if os.path.exists(full):
            imgs_1a.append(os.path.abspath(full).replace("\\", "/"))
        if os.path.exists(crop):
            imgs_1a.append(os.path.abspath(crop).replace("\\", "/"))

    imgs_1a = _maybe_downscale_for_cli(imgs_1a, cli_dir)
    prompt_1a = f"""Read these Marathon (2026 extraction shooter) pre-deployment screenshots:
{chr(10).join(f'- {p}' for p in imgs_1a)}

These are from the lobby/ready-up screens BEFORE deployment. Full screenshots show the game UI, _crop.jpg versions are center-cropped for detail.

**CRITICAL:** If screenshots span multiple lobbies (player swapped), trust the NEWEST one (deploying > run > readyup).

Read and return ONLY valid JSON:
{{
  "map_name": "Perimeter" or "Outpost" or "Dire Marsh" or "Cryo Archive" or null,
  "map_variant": "Day" or "Night" only when the map is Dire Marsh and the variant is explicitly visible, otherwise null,
  "is_ranked": true if "Ranked" text appears ABOVE the map name, false otherwise,
  "player_gamertag": "gamertag of LOCAL player (CENTER of screen, above character)" or null,
  "squad_members": ["all", "visible", "gamertags"] or null — local player is CENTER, mates LEFT/RIGHT,
  "crew_size": "Solo" or "Duo" or "Trio" or null,
  "loadout_value": integer from gear icon ABOVE the loadout grid (e.g. "1.5K" = 1500, "703" = 703) or null
}}

Return ONLY valid JSON, no explanation."""

    # --- Call 2A: Shell Identification ---
    imgs_2a = []
    char_crop = os.path.join(screenshot_dir, "character_crop.jpg")
    face_crop = os.path.join(screenshot_dir, "face_crop.jpg")
    if os.path.exists(char_crop):
        imgs_2a.append(os.path.abspath(char_crop).replace("\\", "/"))
    if os.path.exists(face_crop):
        imgs_2a.append(os.path.abspath(face_crop).replace("\\", "/"))
    # Fallback to deploying_crop if no character crops
    if not imgs_2a:
        dep_crop = os.path.join(screenshot_dir, "deploying_crop.jpg")
        if os.path.exists(dep_crop):
            imgs_2a.append(os.path.abspath(dep_crop).replace("\\", "/"))

    imgs_2a = _maybe_downscale_for_cli(imgs_2a, cli_dir)

    from .game_profiles import get_game_profile, shell_identity_instructions
    profile = get_game_profile()
    shell_names = {name.casefold(): name for name in profile["shells"]}
    shell_refs = ""
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    for shell_path_base in [
        os.path.join(backend_dir, "data", "images", "Shells"),
        os.path.join(os.path.dirname(backend_dir), "frontend", "src", "assets", "shells"),
    ]:
        if os.path.isdir(shell_path_base):
            for f in sorted(os.listdir(shell_path_base)):
                base, suffix = os.path.splitext(f.casefold())
                name = shell_names.get(base.removesuffix("-profile"))
                if name and suffix in (".png", ".webp", ".jpg"):
                    view = "profile" if base.endswith("-profile") else "action pose"
                    shell_refs += f"\n- {name} ({view}): {os.path.abspath(os.path.join(shell_path_base, f)).replace(chr(92), '/')}"
            if shell_refs:
                break

    prompt_2a = f"""Identify the Marathon shell (character class) in these images:
{chr(10).join(f'- {p}' for p in imgs_2a)}
{f'{chr(10)}Shell reference images for comparison:{shell_refs}' if shell_refs else ''}

character_crop.jpg shows the character's full upper body. face_crop.jpg shows the small portrait thumbnail from the loadout grid.

{shell_identity_instructions(profile)}
For an unlabelled portrait, require a clear match to a supplied reference image.
Cosmetic armor and colors vary. Leave the shell unknown if a reliable match is unavailable.

Return ONLY valid JSON:
{{
  "shell_name": "<matching profile name>" or null
}}"""

    # --- Call 3A: Coordinates ---
    imgs_3a = []
    for deploy_name in ['deploy_3', 'deploy_2', 'deploy_1', 'deploy']:
        crop = os.path.join(screenshot_dir, f"{deploy_name}_crop.jpg")
        if os.path.exists(crop):
            imgs_3a.append(os.path.abspath(crop).replace("\\", "/"))

    imgs_3a = _maybe_downscale_for_cli(imgs_3a, cli_dir)
    prompt_3a = f"""Read the spawn coordinates from these Marathon deployment loading screen screenshots:
{chr(10).join(f'- {p}' for p in imgs_3a)}

These show a BLUE or BLACK screen with the map name in large yellow/green text, a description line below it, and TWO DECIMAL NUMBERS stacked vertically in smaller text at the BOTTOM CENTER.

Example: the text might read:
  10.215867
  191.408676

These are precise decimal numbers with 6-9 digits. Read EVERY digit carefully. The first number is X, the second is Y.

If multiple images are provided, use the CLEAREST one where both numbers are fully visible.

Return ONLY valid JSON:
{{
  "spawn_coordinates": [first_number, second_number] or null if not readable
}}

DOUBLE-CHECK your reading before returning. If unsure about ANY digit, return null."""

    # --- Run all three in parallel ---
    from concurrent.futures import ThreadPoolExecutor
    deploy_dir = os.path.dirname(deploy_jpg) if os.path.exists(deploy_jpg) else "."

    pending = {key: (prompt, deploy_dir, label) for key, images, prompt, label in (
        ("1a", imgs_1a, prompt_1a, "Call 1A (Loadout)"),
        ("2a", imgs_2a, prompt_2a, "Call 2A (Shell)"),
        ("3a", imgs_3a, prompt_3a, "Call 3A (Coords)"),
    ) if images}
    child_guard = current_interrupt_guard()
    with ThreadPoolExecutor(max_workers=3) as pool:
        completed = {}
        while pending:
            checkpoint()
            futures = {key: pool.submit(_run_cli_call, *args, child_guard) for key, args in pending.items()}
            for key, future in futures.items():
                try:
                    completed[key] = future.result()
                except cli_registry.Interrupted:
                    if child_guard is not None:
                        continue  # All children yield before the owner parks or retries.
                except Exception as e:
                    print(f"[processor] Call {key} error: {e}")
                del pending[key]
        checkpoint()
        # Preserve the original merge precedence even when a sibling was interrupted.
        for key in ("1a", "2a", "3a"):
            analysis.update(completed.get(key, {}))

    print(f"[processor] Phase 1 merged: map={analysis.get('map_name')} shell={analysis.get('shell_name')} coords={analysis.get('spawn_coordinates')}")

    # --- Call 2: End frames → stats (iterative 20-frame batches at native 4K) ---
    all_end_frames = _get_frame_paths(frames_dir)
    BATCH_SIZE = 20
    # Critical fields we need from end frames
    CRITICAL_FIELDS = ['primary_weapon', 'secondary_weapon', 'survived', 'kills',
                       'combatant_eliminations', 'runner_eliminations', 'loot_value_total']

    # Collect endgame screenshot (death screen / RUN_COMPLETE) + damage crop
    endgame_screenshots = []
    eg_path = os.path.join(os.path.dirname(deploy_jpg), "endgame.jpg")
    if os.path.exists(eg_path):
        endgame_screenshots.append(eg_path)
    eg_damage_path = os.path.join(os.path.dirname(deploy_jpg), "endgame_damage.jpg")
    if os.path.exists(eg_damage_path):
        endgame_screenshots.append(eg_damage_path)
    # Postgame stats screenshots (3-shot burst: banner → stats screen)
    for i in range(1, 4):
        stats_shot = os.path.join(os.path.dirname(deploy_jpg), f"stats_{i}.jpg")
        if os.path.exists(stats_shot):
            endgame_screenshots.append(stats_shot)

    if all_end_frames or endgame_screenshots:
        # Prepend endgame screenshots to the first batch — they show who killed the player
        all_images = _maybe_downscale_for_cli(endgame_screenshots + all_end_frames, cli_dir)
        print(f"[processor] {len(endgame_screenshots)} endgame screenshots + {len(all_end_frames)} end frames")

        # Save copies of end frames to screenshots folder for debugging
        screenshots_dir = os.path.dirname(deploy_jpg) if os.path.exists(deploy_jpg) else None
        if screenshots_dir:
            endframes_dir = os.path.join(screenshots_dir, "endframes")
            os.makedirs(endframes_dir, exist_ok=True)
            for frame_path in all_end_frames:
                checkpoint()
                shutil.copy2(frame_path, os.path.join(endframes_dir, os.path.basename(frame_path)))
            print(f"[processor] Saved {len(all_end_frames)} end frames to {endframes_dir}")
        batches = [all_images[i:i + BATCH_SIZE] for i in range(0, len(all_images), BATCH_SIZE)]

        for batch_idx, batch in enumerate(batches):
            abs_paths = [os.path.abspath(p).replace("\\", "/") for p in batch]
            image_list2 = "\n".join(f"- {p}" for p in abs_paths)

            # Tell Claude what we're still missing if this is a retry
            missing_hint = ""
            if batch_idx > 0:
                missing = [f for f in CRITICAL_FIELDS if analysis.get(f) is None]
                if missing:
                    missing_hint = f"\n\nPREVIOUS BATCH DID NOT FIND: {', '.join(missing)}. Look carefully for the LOADOUT tab (weapons), STATS tab (kills/loot), and death screen."

            # Tell Sonnet which images are high-quality OCR captures vs video frames
            ocr_note = ""
            ocr_files = [p for p in abs_paths if any(n in p for n in ['endgame.jpg', 'endgame_damage.jpg', 'stats_1.jpg', 'stats_2.jpg', 'stats_3.jpg'])]
            if ocr_files:
                ocr_list = ", ".join(os.path.basename(p) for p in ocr_files)
                ocr_note = f"\n\nPRIORITY IMAGES: {ocr_list} are direct 4K screen captures (not video frames). These are the highest quality — read stats, kills, loot, and death info from these FIRST. The remaining images are extracted video frames (lower quality) for finding PROGRESS REPORT and LOADOUT REPORT tabs."

            prompt2 = f"""Read these {len(batch)} Marathon end-of-run screenshot images using your Read tool:
{image_list2}

These are from the END of a Marathon run — stats screens, death screen, loadout report.{missing_hint}{ocr_note}
{PHASE1_CALL2_PROMPT}"""

            frames_parent = os.path.dirname(batch[0])
            cmd2 = [claude_bin, "-p", prompt2, "--model", ai_client.get_model_config("capture")["cli"],
                    "--dangerously-skip-permissions", "--add-dir", frames_parent]

            print(f"[processor] CLI Call 2 batch {batch_idx + 1}/{len(batches)}: {len(batch)} frames...")
            try:
                text2 = _run_claude_cli(cmd2, timeout=600, label=f"CLI Call 2 batch {batch_idx + 1}")
            except Exception as e:
                print(f"[processor] CLI Call 2 batch {batch_idx + 1} failed: {e}")
                continue

            if text2:
                try:
                    stats_data = _validate_phase1(_extract_json(text2))
                    # Merge — non-null values from this batch override
                    for key, val in stats_data.items():
                        if val is not None or key not in analysis:
                            analysis[key] = val
                    print(f"[processor] Batch {batch_idx + 1}: survived={stats_data.get('survived')} "
                          f"kills={stats_data.get('kills')} weapons={stats_data.get('primary_weapon')}/{stats_data.get('secondary_weapon')} "
                          f"loadout_tab={stats_data.get('loadout_tab_found')}")
                except Exception as e:
                    print(f"[processor] Call 2 batch {batch_idx + 1} parse failed: {e}")
                    continue

            # Check if we have all critical fields — stop early if we do
            missing = [f for f in CRITICAL_FIELDS if analysis.get(f) is None]
            if not missing:
                print(f"[processor] All critical fields found after batch {batch_idx + 1}")
                break
            elif batch_idx < len(batches) - 1:
                print(f"[processor] Still missing: {missing} — sending next batch")

    if not analysis:
        raise RuntimeError("Both CLI calls returned no data")

    # Ensure required fields exist
    # Check if any deploy screenshot exists (numbered burst or legacy single)
    _any_deploy = os.path.exists(deploy_jpg) or any(
        os.path.exists(os.path.join(screenshot_dir, f"deploy_{i}.jpg")) for i in range(1, 4)
    )
    analysis.setdefault('loading_screen_found', _any_deploy)
    analysis.setdefault('stats_tab_found', analysis.get('kills') is not None)
    analysis.setdefault('loadout_tab_found', analysis.get('primary_weapon') is not None)

    return analysis


def analyze_frames_phase1(frames_dir: str) -> dict:
    """Analyze extracted frames for Phase 1 stats (no-screenshot path).

    Used when OCR screenshots aren't available, and for FPS escalation retry.
    Uses API (preferred for speed) with CLI fallback.
    """
    frame_paths = _get_frame_paths(frames_dir)
    if not frame_paths:
        raise RuntimeError("No frames found in frames directory")

    print(f"[processor] Phase 1: {len(frame_paths)} total frames extracted")

    # API can handle many images — send all
    if ai_client.prefer_api():
        try:
            return _analyze_frames_with_api(frame_paths, PHASE1_CALL2_PROMPT)
        except Exception as e:
            print(f"[processor] Phase 1 API failed: {e}")
            claude_bin = ai_client.find_cli()
            if claude_bin:
                print("[processor] Falling back to CLI for Phase 1...")
            else:
                raise

    # CLI reads images one at a time — cap at ~40 frames for speed
    # Keep all start frames, subsample end frames
    MAX_CLI_FRAMES = 40
    if len(frame_paths) > MAX_CLI_FRAMES:
        start_frames = [p for p in frame_paths if os.path.basename(p).startswith('start_')]
        end_frames = [p for p in frame_paths if os.path.basename(p).startswith('end_')]
        # Keep all start, subsample end to fill remaining budget
        end_budget = MAX_CLI_FRAMES - len(start_frames)
        if end_budget > 0 and len(end_frames) > end_budget:
            step = len(end_frames) / end_budget
            end_frames = [end_frames[int(i * step)] for i in range(end_budget)]
        frame_paths = start_frames + end_frames
        print(f"[processor] CLI mode: subsampled to {len(frame_paths)} frames ({len(start_frames)} start + {len(end_frames)} end)")

    claude_bin = ai_client.find_cli()
    if claude_bin:
        return _analyze_frames_with_cli(frame_paths, PHASE1_CALL2_PROMPT)

    raise RuntimeError("No Claude auth available for Phase 1")


SPAWN_RETRY_CHUNK = 45        # seconds per retry chunk when searching for loading screen
STATS_RETRY_CHUNK = 30        # seconds per retry chunk when searching backwards for stats
STATS_FPS_ESCALATION = [10, 15, 20, 30]  # fps escalation when Sonnet needs more frames (30 cap)


def _merge_analysis(base: dict, retry: dict) -> None:
    """Merge retry results into base — fills gaps, never overwrites existing data."""
    for key, value in retry.items():
        if value is not None and (base.get(key) is None or base.get(key) == 0):
            base[key] = value


def _extract_end_frames(video_path: str, frames_dir: str, start_sec: float, duration: float, fps: float) -> bool:
    """Extract end frames from a specific window. Returns True on success."""
    res = _frame_resolution(video_path)
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', str(start_sec), '-t', str(duration),
        '-i', video_path,
        '-vf', f'scale={res}:-2,fps={fps}',
        '-q:v', '3',
        os.path.join(frames_dir, 'end_%04d.jpg'),
    ]
    result = _extract_frame_batch(cmd, timeout=60)
    if result.returncode != 0:
        print(f"[processor] FFmpeg end frame extraction failed: {result.stderr[:200]}")
        return False
    return True


def _maybe_expand_and_retry(
    analysis: dict, video_path: str, frames_dir: str, video_duration: float
) -> dict:
    """If key screens weren't found, expand the search and retry.

    Spawn search: iterates forward in 45s chunks from the initial window until found
    or video ends. Spawn coordinates are critical for map tracking.

    Stats search: if Sonnet needs more frames (fps too low), re-extracts at higher fps.
    Then iterates backwards in 30s chunks from the end until found or video exhausted.
    """
    loading_found = analysis.get("loading_screen_found", True)
    stats_found = analysis.get("stats_tab_found", True)
    needs_more_frames = analysis.get("stats_tab_needs_more_frames", False)

    if loading_found and stats_found:
        return analysis

    # -- Stats: adaptive fps escalation if Sonnet sees tabs but can't read them --
    if needs_more_frames and not stats_found:
        end_window_start = max(0, video_duration - 30)
        for boost_fps in STATS_FPS_ESCALATION:
            print(f"[processor] Stats tab seen but frames too fast, re-extracting at {boost_fps}fps...")
            if _extract_end_frames(video_path, frames_dir, end_window_start, 30, boost_fps):
                try:
                    retry = analyze_frames_phase1(frames_dir)
                    _merge_analysis(analysis, retry)
                    stats_found = retry.get("stats_tab_found", False)
                    needs_more_frames = retry.get("stats_tab_needs_more_frames", False)
                    if stats_found:
                        analysis["stats_tab_found"] = True
                        print(f"[processor] Stats found at {boost_fps}fps!")
                        break
                    if not needs_more_frames:
                        # Sonnet no longer asking for more frames — stop escalating
                        break
                except Exception as e:
                    print(f"[processor] {boost_fps}fps retry failed: {e}")
                    break

    # -- Stats: iterate backwards through video in chunks --
    if not stats_found:
        # Start searching backwards from -60s (we already checked last 30s)
        search_end = video_duration - 30  # already checked this window
        while not stats_found and search_end > 30:
            window_start = max(0, search_end - STATS_RETRY_CHUNK)
            window_duration = search_end - window_start
            print(f"[processor] Stats not found, searching {window_start:.0f}-{search_end:.0f}s...")

            if _extract_end_frames(video_path, frames_dir, window_start, window_duration, FRAME_FPS_END):
                try:
                    retry = analyze_frames_phase1(frames_dir)
                    stats_found = retry.get("stats_tab_found", False)

                    if stats_found:
                        _merge_analysis(analysis, retry)
                        analysis["stats_tab_found"] = True
                        analysis["loadout_tab_found"] = retry.get("loadout_tab_found", analysis.get("loadout_tab_found"))
                        print(f"[processor] Stats found at {window_start:.0f}-{search_end:.0f}s!")
                        break

                    # Check if it needs more frames in this window — escalate fps
                    if retry.get("stats_tab_needs_more_frames"):
                        for boost_fps in STATS_FPS_ESCALATION:
                            print(f"[processor] Stats seen at {window_start:.0f}-{search_end:.0f}s, trying {boost_fps}fps...")
                            if _extract_end_frames(video_path, frames_dir, window_start, window_duration, boost_fps):
                                try:
                                    boost_retry = analyze_frames_phase1(frames_dir)
                                    stats_found = boost_retry.get("stats_tab_found", False)
                                    if stats_found:
                                        _merge_analysis(analysis, boost_retry)
                                        analysis["stats_tab_found"] = True
                                        print(f"[processor] Stats found at {boost_fps}fps at {window_start:.0f}-{search_end:.0f}s!")
                                        break
                                    if not boost_retry.get("stats_tab_needs_more_frames"):
                                        break  # stop escalating
                                except Exception as e:
                                    print(f"[processor] {boost_fps}fps boost failed: {e}")
                                    break
                        if stats_found:
                            break

                    _merge_analysis(analysis, retry)
                except Exception as e:
                    print(f"[processor] Stats chunk analysis failed: {e}")
                    break

            search_end = window_start

        if not stats_found:
            print(f"[processor] Stats tab not found after searching entire video")

    # -- Spawn: iterate forward through video in chunks --
    search_offset = FRAME_DURATION_START

    while not loading_found and search_offset < video_duration:
        chunk_end = min(search_offset + SPAWN_RETRY_CHUNK, video_duration)
        chunk_duration = chunk_end - search_offset
        print(f"[processor] Loading screen not found, searching {search_offset:.0f}-{chunk_end:.0f}s...")

        res = _frame_resolution(video_path)
        cmd = [
            'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
            '-ss', str(search_offset), '-t', str(chunk_duration),
            '-i', video_path,
            '-vf', f'scale={res}:-2,fps={FRAME_FPS_START}',
            '-q:v', '3',
            os.path.join(frames_dir, 'start_%04d.jpg'),
        ]
        result = _extract_frame_batch(cmd, timeout=60)
        if result.returncode != 0:
            print(f"[processor] FFmpeg start frame chunk failed: {result.stderr[:200]}")
            break

        try:
            print(f"[processor] Analyzing chunk {search_offset:.0f}-{chunk_end:.0f}s for spawn...")
            retry = analyze_frames_phase1(frames_dir)
            loading_found = retry.get("loading_screen_found", False)

            if loading_found:
                print(f"[processor] Loading screen found at {search_offset:.0f}-{chunk_end:.0f}s!")
                for key in ("map_name", "spawn_coordinates", "spawn_location", "loading_screen_found"):
                    if retry.get(key) is not None:
                        analysis[key] = retry[key]
                break

            _merge_analysis(analysis, retry)
        except Exception as e:
            print(f"[processor] Chunk analysis failed: {e}")
            break

        search_offset = chunk_end

    if not loading_found:
        print(f"[processor] Loading screen not found after searching entire video ({video_duration:.0f}s)")

    return analysis



# -- Phase 2 analysis (video -> narrative) ---------------------------------

def _get_phase1_context(run_id: int | None) -> str:
    """Fetch Phase 1 stats from DB and format as context for Phase 2 prompt."""
    if not run_id:
        return ""
    try:
        from .database import SessionLocal
        from .models import Run
        db = SessionLocal()
        run = db.query(Run).filter(Run.id == run_id).first()
        if not run:
            db.close()
            return ""

        lines = ["PHASE 1 STATS (already extracted — use these as ground truth for your analysis):"]
        lines.append(f"- Survived: {'Yes (EXFILTRATED)' if run.survived else 'No (ELIMINATED)' if run.survived is not None else 'Unknown'}")
        if run.killed_by:
            lines.append(f"- Killed by: {run.killed_by}")
        if run.damage_contributors:
            import json
            try:
                contribs = json.loads(run.damage_contributors) if isinstance(run.damage_contributors, str) else run.damage_contributors
                contrib_strs = [f"{c['name']} ({c['damage']} dmg{', finisher' if c.get('finished') else ''})" for c in contribs]
                lines.append(f"- Damage contributors: {', '.join(contrib_strs)}")
            except Exception as e:
                print(f"[video_processor] Failed to parse damage contributors JSON: {e}")
        if run.combatant_eliminations is not None:
            lines.append(f"- Combatant Eliminations (PvE kills): {run.combatant_eliminations}")
        if run.runner_eliminations is not None:
            lines.append(f"- Runner Eliminations (PvP kills): {run.runner_eliminations} — you MUST find EXACTLY {run.runner_eliminations} pvp_kill clip(s) in the video. If you cannot find them, explain what you see instead. Do NOT fabricate kills or mislabel PvE kills as PvP.")
        if run.crew_revives is not None and run.crew_revives > 0:
            lines.append(f"- Crew Revives: {run.crew_revives} — you MUST find EXACTLY {run.crew_revives} revive clip(s) in the video")
        if run.duration_seconds:
            mins, secs = divmod(run.duration_seconds, 60)
            lines.append(f"- Run Time: {mins}:{secs:02d}")
        if run.loot_value_total is not None:
            lines.append(f"- Loot Value: {int(run.loot_value_total)}")
        if run.primary_weapon:
            lines.append(f"- Primary Weapon: {run.primary_weapon}")
        if run.secondary_weapon:
            lines.append(f"- Secondary Weapon: {run.secondary_weapon}")
        if run.map_name:
            lines.append(f"- Map: {run.map_name}")

        db.close()
        return "\n".join(lines)
    except Exception as e:
        print(f"[processor-p2] Failed to fetch Phase 1 context: {e}")
        return ""


def _verify_hud_events(raw_analysis: str, video_path: str, phase1_context: str) -> str:
    """Call 1.5 — HUD crop verification for kill/death/health events.

    Crops the bottom-left HUD region (squad list, health bar, kill feed)
    from frames at COMBAT timestamps identified by Call 1. Sends these
    focused crops to haiku to read the HUD text accurately.

    Returns a text summary of verified HUD events, or empty string on failure.
    """
    import re
    from PIL import Image

    claude_bin = ai_client.find_cli()
    if not claude_bin:
        return ""

    # Parse combat timestamps from analyst output
    # Matches patterns like [0:30 - 1:05], [00:00:30 - 00:01:05], [30 - 65]
    combat_timestamps = []
    for line in raw_analysis.split("\n"):
        line_upper = line.upper()
        if any(cat in line_upper for cat in ["COMBAT", "DEATH", "EXTRACTION", "CLOSE"]):
            # Extract start timestamp
            ts_match = re.search(r'\[(\d+:?\d*:?\d*)', line)
            if ts_match:
                ts_str = ts_match.group(1)
                parts = ts_str.split(":")
                if len(parts) == 3:
                    secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                elif len(parts) == 2:
                    secs = int(parts[0]) * 60 + int(parts[1])
                else:
                    secs = int(parts[0])
                combat_timestamps.append(secs)

    if not combat_timestamps:
        print(f"[processor-p2] HUD verify: no combat timestamps found in analysis")
        return ""

    # Limit to max 20 timestamps to keep costs down
    if len(combat_timestamps) > 20:
        step = len(combat_timestamps) / 20
        combat_timestamps = [combat_timestamps[int(i * step)] for i in range(20)]

    # Extract frames at combat timestamps directly from video, then crop HUD region.
    # Uses ffmpeg to seek to each timestamp — fast since it's just single frames.
    abs_video = os.path.abspath(video_path)
    rec_name = os.path.basename(video_path).replace(".mp4", "")
    rec_dir = os.path.dirname(abs_video)
    hud_crops_dir = os.path.join(rec_dir, f"hud_crops_{rec_name.replace('run_', '')}")
    os.makedirs(hud_crops_dir, exist_ok=True)

    crop_paths = []
    for ts in combat_timestamps:
        frame_path = os.path.join(hud_crops_dir, f"full_{ts}s.jpg")
        crop_path = os.path.join(hud_crops_dir, f"hud_{ts}s.jpg")
        # Extract single frame at this timestamp
        cmd = [
            'ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
            '-ss', str(ts), '-i', abs_video,
            '-vframes', '1', '-q:v', '3', frame_path,
        ]
        try:
            run_media(cmd, timeout=15)
        except Exception as e:
            print(f"[processor-p2] HUD frame extract failed at {ts}s: {e}")
            continue
        if not os.path.exists(frame_path):
            continue
        # Crop bottom-left HUD region: 0-57% width, 58-100% height
        try:
            img = Image.open(frame_path)
            w, h = img.size
            crop = img.crop((0, int(h * 0.58), int(w * 0.57), h))
            crop.save(crop_path, quality=90)
            crop_paths.append((ts, crop_path))
            os.remove(frame_path)  # Clean up full frame, keep only crop
        except Exception as e:
            print(f"[processor-p2] HUD crop failed at {ts}s: {e}")

    if not crop_paths:
        print(f"[processor-p2] HUD verify: no crops generated")
        return ""

    print(f"[processor-p2] HUD verify: {len(crop_paths)} crops from combat segments")

    # Build verification prompt with image paths
    crop_list = "\n".join([f"- {os.path.abspath(p).replace(chr(92), '/')} (timestamp: {ts}s)" for ts, p in crop_paths])

    verify_prompt = f"""Read the HUD elements from these Marathon gameplay screenshots. Each image is a crop of the bottom-left HUD showing: squad list (left), health bar (bottom), and kill feed text (center).

{phase1_context}

For EACH image, report what you see:
1. KILL FEED (center text): "RUNNER ELIM" (PvP kill), "COMBATANT ELIM" (PvE kill), "FINISHER" (you got the kill), or nothing
2. HEALTH: Is the player's health bar critical (mostly red/pink)? Normal? Full?
3. SQUAD: Any teammate showing "ELIMINATED" (dead) or "REVIVING" status?
4. TOP LINE: Any "[Name] ☠ [Name]" kill notification? If so, who killed who?

Images to read:
{crop_list}

Read each image file using the Read tool, then output a simple list:
[timestamp]s: KILL_FEED: ... | HEALTH: ... | SQUAD: ... | KILLFEED_TOP: ...

Be precise — "RUNNER ELIM" means a runner (human player with #tag) was killed. "COMBATANT ELIM" means a PvE enemy (UESC) was killed. These are DIFFERENT. Note consecutive PvE kills as a streak."""

    cmd = [claude_bin, "-p", verify_prompt, "--model", "haiku",
           "--dangerously-skip-permissions", "--add-dir", hud_crops_dir]

    try:
        result = _run_claude_cli(cmd, timeout=300, label="HUD verification")
    except Exception as e:
        print(f"[processor-p2] HUD verify failed: {e}")
        return ""

    print(f"[processor-p2] HUD verify complete — {len(result)} chars")

    # Clean up crops
    try:
        import shutil
        shutil.rmtree(hud_crops_dir, ignore_errors=True)
    except Exception:
        pass

    return result


def _phase2_format_to_json(raw_analysis: str, phase1_context: str, max_retries: int = 2,
                           hud_verification: str = "") -> dict:
    """Call 2 — cheap text-only call to convert raw narrative into JSON.

    Takes the raw timeline + events text from Call 1 and formats it into
    the required JSON schema. Uses haiku for speed/cost since no images.
    Retries are nearly free (~$0.001 per attempt).
    """
    claude_bin = ai_client.find_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    hud_section = ""
    if hud_verification:
        hud_section = f"""
=== HUD VERIFICATION (ground truth — use this to correct the analyst's event labels) ===
{hud_verification}
=== END HUD VERIFICATION ===

IMPORTANT: The HUD verification above was read directly from game screenshots. Use it to:
- Confirm pvp_kill events: frames showing "RUNNER ELIM" or "[Name] ☠ [RunnerName#tag]" = confirmed pvp_kill
- Confirm PvE kills: "COMBATANT ELIM" = PvE, NOT pvp_kill. But 3+ rapid PvE kills = clip-worthy "combat" highlight
- Confirm close_call: frames showing critical/red health bar during combat
- Confirm revive: frames showing "REVIVING..." in squad list
- If the analyst missed a pvp_kill but HUD shows "RUNNER ELIM", ADD it as a highlight
- If the analyst labeled something as pvp_kill but HUD shows "COMBATANT ELIM", CHANGE it to "combat"
"""

    format_prompt = f"""Convert this gameplay analysis into a JSON object. Do NOT add or change any information — just reformat what's already there.

{phase1_context}

=== RAW ANALYSIS ===
{raw_analysis}
=== END RAW ANALYSIS ===
{hud_section}
Using the timeline segments, events,{' and HUD verification' if hud_section else ''} above, produce this exact JSON structure:
{{
  "grade": "S, A, B, C, D, or F",
  "summary": "Narrative story in second person (you). Scale: F/D or <3min = 1-2 sentences; C or 3-5min = 1 short paragraph; B or 5-10min = 1-2 paragraphs; A/S or 10+min = 2-4 paragraphs. Sports commentator recap style.",
  "highlights": [
    {{
      "timestamp_seconds": number,
      "duration_seconds": number,
      "type": "pvp_kill" or "combat" or "death" or "revive" or "close_call" or "extraction" or "loot" or "funny",
      "description": "What happens at this timestamp"
    }}
  ]
}}

GRADING CRITERIA — Marathon is an EXTRACTION shooter. Survival and loot matter MORE than kills.
Weight: Survival (35%) > Runner Kills (25%) > Loot (15%) > Revives (10%) > PvE Kills (5%) > Base (10%)
- S: Extracted with high loot ($3k+), runner kills, long run (10+ min). OR exceptional loot ($5k+).
- A: Extracted with good loot ($1k+), some kills. OR survived a long dangerous run (10+ min).
- B: Extracted with modest loot, or died mid-run but put up a real fight.
- C: Extracted quickly with minimal loot and no kills. OR died in an average firefight.
- D: Died relatively quickly with little to show (<3 min).
- F: Died almost immediately (<1 min), no kills, no loot.

Convert timestamps like "0:05:30" or "5:30" to seconds (e.g. 330). Output ONLY the JSON — no commentary, no markdown fences."""

    for attempt in range(max_retries + 1):
        checkpoint()
        cmd = [claude_bin, "-p", format_prompt, "--model", "haiku",
               "--dangerously-skip-permissions"]
        print(f"[processor-p2] Formatter call {attempt + 1}/{max_retries + 1}...")

        try:
            output = _run_claude_cli(cmd, timeout=120, label=f"Phase 2 formatter attempt {attempt + 1}")
        except Exception as e:
            print(f"[processor-p2] Formatter failed on attempt {attempt + 1}: {e}")
            continue

        if not output:
            print(f"[processor-p2] Formatter returned empty on attempt {attempt + 1}")
            continue

        try:
            return _extract_json(output)
        except ValueError as e:
            print(f"[processor-p2] Formatter JSON parse failed attempt {attempt + 1}: {e}")
            if attempt == max_retries:
                raise

    raise RuntimeError("Phase 2 formatter failed after all retries")


# -- Combat hot zones (kill feed events logged during recording) -------------

def _load_combat_events(video_path: str) -> list[dict]:
    """Load kill feed events from the .events sidecar (JSONL written live
    during recording). Returns [] when absent — all consumers degrade to the
    flat extraction path."""
    events = []
    path = video_path + ".events"
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event.get("t"), (int, float)):
                        events.append(event)
    except Exception as e:
        print(f"[processor-p2] Failed to read events sidecar: {e}")
    return events


def _build_hot_zones(events: list[dict], duration: float | None,
                     endgame_ts: float | None = None,
                     pre: float = 8.0, post: float = 8.0,
                     max_zones: int = 25) -> list[tuple[int, int]]:
    """Merge event timestamps (±pre/post seconds) into combat windows.

    Returns [(start_sec, end_sec), ...] sorted and non-overlapping. The
    endgame timestamp is included so death/extraction is always covered.
    """
    points = sorted(e["t"] for e in events)
    if endgame_ts:
        points.append(endgame_ts)
        points.sort()
    if not points:
        return []

    zones: list[list[float]] = []
    for t in points:
        start = max(0.0, t - pre)
        end = t + post
        if duration:
            end = min(end, duration)
        if zones and start <= zones[-1][1]:
            zones[-1][1] = max(zones[-1][1], end)
        else:
            zones.append([start, end])

    return [(int(s), int(max(e - s, 1)) + int(s)) for s, e in zones[:max_zones]]


def _read_endgame_ts(video_path: str) -> float | None:
    try:
        with open(video_path + ".endgame") as f:
            return float(f.read().strip())
    except Exception:
        return None


def _events_context_block(events: list[dict]) -> str:
    """Human-readable kill feed event list for the Phase 2 prompts."""
    if not events:
        return ""
    lines = []
    for e in events[:40]:
        t = int(e["t"])
        lines.append(f"  [{t // 60}:{t % 60:02d}] {e.get('text', 'elimination')}")
    return (
        "\nCONFIRMED KILL FEED EVENTS (OCR'd live from the HUD during the run — "
        "treat these timestamps as ground truth for eliminations):\n"
        + "\n".join(lines) + "\n"
    )


def _analyze_phase2_with_cli(video_path: str, run_id: int | None = None) -> dict:
    """Phase 2 narrative analysis via two CLI calls.

    Call 1 (Analyst): Watches video, extracts frames, produces raw timeline + events.
        - Expensive (video + images), but no JSON requirement — just write naturally.
        - This is what Claude already does well; it fails at JSON formatting, not analysis.

    Call 2 (Formatter): Takes raw text, converts to JSON schema.
        - Cheap (text only, haiku), retryable (~$0.001 per attempt).
        - If Call 1 produced good analysis, Call 2 almost never fails.
    """
    claude_bin = ai_client.find_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    abs_path = os.path.abspath(video_path).replace("\\", "/")
    phase1_context = _get_phase1_context(run_id)

    # Smart frame extraction: when the live kill feed gave us confirmed combat
    # timestamps, sample those windows densely (2fps) and the rest sparsely
    # (1 frame per 4s) instead of a flat 1fps pass over the whole video —
    # fewer frames to read, better detail exactly where the fights are.
    events = _load_combat_events(video_path)
    zones = _build_hot_zones(
        events, _get_video_duration(video_path), endgame_ts=_read_endgame_ts(video_path)
    ) if events else []
    events_context = _events_context_block(events)

    if zones:
        zone_cmds = "\n".join(
            f'   ffmpeg -ss {zs} -t {max(1, ze - zs)} -i VIDEO -vf "fps=2,{_drawtext(zs)}" -q:v 3 OUTPUT_DIR/zone{i:02d}_%03d.jpg'
            for i, (zs, ze) in enumerate(zones, 1)
        )
        extraction_step = (
            "2. Extract frames with this two-pass plan (the combat windows are confirmed from the live kill feed):\n"
            "   Base pass — 1 frame every 4 seconds for overall context:\n"
            f'   ffmpeg -i VIDEO -vf "fps=0.25,{_drawtext()}" -q:v 3 OUTPUT_DIR/base_%04d.jpg\n'
            "   Combat passes — 2fps inside each confirmed combat window:\n"
            f"{zone_cmds}\n"
            "   Every frame has its real MM:SS timestamp burned into the top-left corner (the combat passes use a pts offset so the timestamps stay correct)."
        )
    else:
        extraction_step = (
            "2. Extract frames at 1fps using ffmpeg with burned-in timestamps. Use this exact command:\n"
            f'   ffmpeg -i VIDEO -vf "fps=1,{_drawtext()}" -q:v 3 OUTPUT_DIR/frame_%04d.jpg\n'
            "   This overlays MM:SS timestamps on each frame so you can read exact times directly from the images."
        )

    # ── Call 1: Analyst (expensive, video + frames) ──
    analyst_prompt = f"""There is a gameplay video file at: {abs_path}

Use ffmpeg to extract frames from the video, then read them to analyze the gameplay. Steps:
1. Use ffprobe to get the video duration
{extraction_step}
3. Read the extracted frames — the timestamp is BURNED INTO each frame in the top-left corner. Use THESE visible timestamps for your highlight timestamps, not frame index math.
4. After analyzing ALL frames, output your full analysis.

You do NOT need to output JSON. Just output plain text analysis.

{phase1_context}
{events_context}

You are analyzing a recorded Marathon (Bungie 2026 extraction shooter) gameplay run.
The run's stats have ALREADY been extracted by Phase 1. Do NOT extract stats. This is ONLY for narrative analysis.

Complete these steps IN ORDER:

=== STEP 1: SCENE INVENTORY ===
Go through every frame and classify the video into segments:
  [TIMESTAMP_START - TIMESTAMP_END] CATEGORY — brief note
Categories: IDLE, COMBAT, MENU, DEATH, EXTRACTION, POSTGAME, LOADING

=== STEP 2: EVENT IDENTIFICATION ===
Review ONLY COMBAT, DEATH, or EXTRACTION segments. For each one identify:
- Is this a pvp_kill, death, revive, close_call, extraction, combat, loot, or funny?
- Who was involved? What happened?
- Use the BURNED-IN timestamps from the frames.

MARATHON HUD GUIDE:
- TIMER: Top-left, red pill countdown
- KILL FEED: Top-left area, "[PlayerName] eliminated [TargetName]". Runner names have #numbers.
- CROSSHAIR: White flash = hit markers. Red X = headshot.
- DEATH SCREEN: "NEURAL LINK SEVERED", killer info on right.
- EXTRACTION: "MATTER TRANSFER IN" countdown.

=== STEP 3: SUMMARY ===
Write a brief narrative summary of the run in second person ("you"). Sports commentator recap style.
Assign a grade (S/A/B/C/D/F) based on: Survival (35%), Runner Kills (25%), Loot (15%), Revives (10%), PvE (5%), Base (10%).

Output all three steps as plain text. Do NOT output JSON."""

    video_dir = os.path.dirname(abs_path)
    cmd = [claude_bin, "-p", analyst_prompt, "--model", ai_client.get_model_config("capture")["cli"],
           "--dangerously-skip-permissions", "--add-dir", video_dir]
    print(f"[processor-p2] Call 1: Analyst — watching video...")

    raw_analysis = ""
    try:
        checkpoint()
        raw_analysis = _run_claude_cli(cmd, timeout=1800, label="Phase 2 analyst")
    except RuntimeError as e:
        raise RuntimeError(str(e)) from e

    if not raw_analysis:
        raise RuntimeError("Phase 2 analyst returned no output")

    for line in raw_analysis.splitlines()[:20]:
        preview = line[:200] if len(line) > 200 else line
        print(f"[cli-p2] {preview}".encode('ascii', errors='replace').decode())

    print(f"[processor-p2] Call 1 complete — {len(raw_analysis)} chars of analysis")

    # Try extracting JSON from Call 1 output first (sometimes Claude includes it anyway)
    try:
        result = _extract_json(raw_analysis)
        print(f"[processor-p2] JSON found in analyst output — skipping formatter")
        return result
    except ValueError:
        pass

    # ── Call 1.5: HUD Verification (cheap, cropped images, haiku) ──
    hud_verification = ""
    try:
        hud_verification = _verify_hud_events(raw_analysis, video_path, phase1_context)
    except Exception as e:
        print(f"[processor-p2] HUD verification failed (non-fatal): {e}")

    # ── Call 2: Formatter (cheap, text only, haiku) ──
    print(f"[processor-p2] Call 2: Formatter — converting to JSON...")
    return _phase2_format_to_json(raw_analysis, phase1_context, hud_verification=hud_verification)


def _drawtext(offset: int | None = None) -> str:
    """ffmpeg drawtext filter that burns the real MM:SS timestamp into the frame's
    top-left corner. Combat passes seek with -ss (which resets PTS), so the offset
    arg keeps the visible timestamps absolute. Shared by the CLI and API Phase-2 paths."""
    ts = "%{pts\\:hms}" if offset is None else "%{pts\\:hms\\:" + str(offset) + "}"
    return ("drawtext=text='" + ts + "':x=10:y=10:fontsize=36:fontcolor=white:"
            "box=1:boxcolor=black@0.5:boxborderw=5")


def _extract_phase2_frames_for_api(video_path: str, frames_dir: str, max_frames: int = 100) -> list[str]:
    """Extract timestamp-burned sampled frames for the API Phase-2 path, mirroring
    the CLI analyst's sampling: a sparse 0.25fps base pass plus dense 2fps passes
    inside confirmed combat windows. Lets the API path reason over a few MB of
    frames instead of base64-ing the entire multi-GB mp4. All combat-zone frames
    are kept (they hold the highlights); the base pass is subsampled to fit the
    per-request budget (Anthropic accepts up to 100 images)."""
    os.makedirs(frames_dir, exist_ok=True)
    events = _load_combat_events(video_path)
    duration = _get_video_duration(video_path)
    zones = _build_hot_zones(
        events, duration, endgame_ts=_read_endgame_ts(video_path)
    ) if events else []

    # Base pass — 1 frame every 4s for overall context.
    run_media(
        ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-i', video_path,
         '-vf', f'fps=0.25,{_drawtext()}', '-q:v', '4',
         os.path.join(frames_dir, 'base_%04d.jpg')],
        text=True, timeout=600,
    )
    # Combat passes — 2fps inside each confirmed window (pts offset keeps ts real).
    for i, (zs, ze) in enumerate(zones, 1):
        run_media(
            ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
             '-ss', str(zs), '-t', str(max(1, ze - zs)), '-i', video_path,
             '-vf', f'fps=2,{_drawtext(zs)}', '-q:v', '3',
             os.path.join(frames_dir, f'zone{i:02d}_%03d.jpg')],
            text=True, timeout=300,
        )

    zone_frames = sorted(glob_mod.glob(os.path.join(frames_dir, 'zone*.jpg')))[:max_frames]
    base_frames = sorted(glob_mod.glob(os.path.join(frames_dir, 'base_*.jpg')))
    budget = max(0, max_frames - len(zone_frames))
    if base_frames and budget and len(base_frames) > budget:
        step = len(base_frames) / budget
        base_frames = [base_frames[int(i * step)] for i in range(budget)]
    elif not budget:
        base_frames = []
    return sorted(zone_frames + base_frames)


def _analyze_phase2_with_api(video_path: str, run_id: int | None = None) -> dict:
    """Phase 2 narrative via API (fallback). Samples timestamp-burned frames and
    sends those (a few MB, auto-downscaled to 1568px by the API encoder) instead
    of base64-ing the whole mp4 — which was hundreds of MB to GBs on the wire."""
    phase1_context = _get_phase1_context(run_id)
    events_context = _events_context_block(_load_combat_events(video_path))

    frames_dir = os.path.join(os.path.dirname(os.path.abspath(video_path)), "_p2frames_api")
    try:
        frames = _extract_phase2_frames_for_api(video_path, frames_dir)
        if not frames:
            raise RuntimeError("no frames extracted for API Phase 2")
        total_mb = sum(os.path.getsize(f) for f in frames) / (1024 * 1024)
        print(f"[processor-p2] Sending {len(frames)} sampled frames ({total_mb:.1f}MB) to API for narrative...")

        frame_note = (
            f"You are given {len(frames)} sampled frames from a gameplay run. Each frame has its "
            "real MM:SS timestamp burned into the TOP-LEFT corner — use those visible timestamps for "
            "all highlight timings (the frames are not necessarily in time order).\n\n"
        )
        prompt_text = frame_note
        if phase1_context:
            prompt_text += f"{phase1_context}\n\n"
        prompt_text += PHASE2_PROMPT
        if events_context:
            prompt_text += f"\n{events_context}"

        checkpoint()
        result = ai_client.run_api_prompt(
            prompt_text,
            images=frames,
            model=ai_client.get_model_config("capture")["api"],
            max_tokens=4096,
        )
        return _extract_json(result)
    finally:
        try:
            shutil.rmtree(frames_dir, ignore_errors=True)
        except Exception:
            pass


def analyze_video_phase2(video_path: str, run_id: int | None = None) -> dict:
    """Phase 2: analyze video for narrative content. CLI first, API fallback."""
    claude_bin = ai_client.find_cli()
    if claude_bin:
        try:
            return _analyze_phase2_with_cli(video_path, run_id=run_id)
        except Exception as e:
            print(f"[processor-p2] CLI failed: {e}")
            if settings.anthropic_api_key:
                print("[processor-p2] Falling back to API for Phase 2...")
            else:
                raise

    if settings.anthropic_api_key:
        checkpoint()
        return _analyze_phase2_with_api(video_path, run_id=run_id)

    raise RuntimeError("No Claude auth available for Phase 2")



# -- Clip cutting -----------------------------------------------------------

def _generate_sprite_sheet(video_path: str, duration: float, *, prepared=None, clip_poster=None,
                           clip_source=None, clip_start=0.0) -> bool:
    """Generate a sprite sheet (thumbnail grid) for hover scrub preview."""
    base = Path(video_path)
    sprite_path = base.with_name(base.stem + "_sprite.jpg")
    meta_path = sprite_path.with_suffix(".json")
    temporary_meta = meta_path.with_name(f".runlog-{uuid.uuid4().hex}.json")
    try:
        # Frame count: 3 frames per second of clip, minimum 30, cap at 300
        total_frames = min(300, max(30, int(duration * 3)))
        fps = total_frames / max(1, duration)
        cols = min(10, total_frames)
        rows = math.ceil(total_frames / cols)

        # The portable fallback scans the entire recording on one CPU thread.
        # Keep the same short-clip budget, with the ceiling used for long media jobs.
        timeout = max(30, min(21600, int(duration * 1.2)))

        if clip_source is not None and clip_poster is not None:
            from .review_samples import current_review_samples
            owner = current_review_samples()
            try:
                if owner and owner.clip_samples.render(clip_source, video_path, clip_start, duration, sprite_path, clip_poster):
                    temporary_meta.write_text(json.dumps({"cols": cols, "rows": rows, "frames": total_frames}), encoding="utf-8")
                    temporary_meta.replace(meta_path)
                    return True
            except (OSError, ValueError, RuntimeError, KeyError, IndexError, ArithmeticError, subprocess.SubprocessError) as error:
                print(f"[processor] Generating clip preview from its video: {error}")
                clip_poster.unlink(missing_ok=True)
        hardware = decode_options(video_path)
        split_sheet = False
        if hardware and total_frames == 300:
            stream = next(iter(sampling_info(video_path).get("streams", ())), {})
            width, height = stream.get("width", 0), stream.get("height", 0)
            if 0 < height <= width:
                # The largest landscape intermediate is 300 square 384px YUV420 frames.
                try:
                    split_sheet = shutil.disk_usage(base.parent).free >= 65 * 1024**2
                except OSError:
                    pass
        options = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
                   '-threads', '1', '-filter_threads', '1']
        tile = f'tile={cols}x{rows}'
        jpeg = ['-q:v', '5', '-frames:v', '1', '-threads', '1']
        if total_frames == 300:
            from .api.settings_api import get_config_value
            if get_config_value("resource_mode") == "low":
                # Standard Huffman tables encode the same coefficients without
                # buffering every block of the full grid for frequency analysis.
                jpeg.extend(['-huffman', 'default'])
        modes = decode_modes(hardware)
        if prepared and prepared.matches(video_path, duration):
            try:
                if prepared.jpeg_size:
                    prepared.publish_jpeg(sprite_path)
                else:
                    write_media([*options, "-f", "yuv4mpegpipe", "-i", "pipe:0", "-vf", tile, *jpeg],
                                sprite_path, timeout=30, minimum_bytes=5001, input_file=prepared.file)
                modes = ()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                print(f"[processor] Retrying full preview from the recording: {error}")
        for mode in modes:
            sampling = f'fps={fps}'
            filters = [mode.sample_filter(sampling) if mode else sampling]
            source = [*options, *(mode.input_args if mode else ()), '-i', video_path, '-vf']
            try:
                if clip_poster is not None:
                    # cut_clips maps one video stream. Both images use its presentation
                    # clock; trim selects the first frame at or after the poster time.
                    poster_time = max(0, min(4, duration - 1))
                    poster = f'trim=start={poster_time},trim=end_frame=1'
                    if mode:
                        poster += ',hwdownload,format=nv12,format=yuv420p'
                    grid = ','.join([*filters, 'scale=384:-1', tile])
                    graph = f'[0:v:0]split[v][p];[v]{grid}[grid];[p]{poster},scale=384:-1[poster]'
                    try:
                        with clip_poster.open('w+b', buffering=0) as poster_file:
                            write_media([*options, '-filter_complex_threads', '1',
                                         *(mode.input_args if mode else ()), '-i', video_path,
                                         '-filter_complex', graph, '-map', '[poster]', *jpeg,
                                         '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1',
                                         '-map', '[grid]', *jpeg], sprite_path, timeout=timeout,
                                        minimum_bytes=5001, output_file=poster_file)
                        break
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        clip_poster.unlink(missing_ok=True)
                        clip_poster = None
                        if mode:
                            raise
                        # A combined-output failure can still leave a usable single-output path.
                if mode and split_sheet:
                    # Release the decoder before the full-grid JPEG encoder allocates its
                    # buffers. Y4M keeps the scaled pixels, range and sample aspect ratio.
                    # A match during assembly retries only the JPEG from completed samples.
                    with TemporaryDirectory(prefix=".runlog-sprite-", dir=base.parent) as scratch:
                        thumbnails = Path(scratch) / "samples.y4m"
                        sample_filter = ','.join([*filters, 'scale=384:-1:out_range=full'])
                        write_media([*source, sample_filter, '-frames:v', str(total_frames), '-threads', '1',
                                     '-pix_fmt', 'yuv420p', '-fps_mode', 'passthrough', '-f', 'yuv4mpegpipe'],
                                    thumbnails, timeout=timeout)
                        write_media([*options, '-i', str(thumbnails), '-vf', tile, *jpeg],
                                    sprite_path, timeout=30, minimum_bytes=5001)
                else:
                    combined = ','.join([*filters, 'scale=384:-1', tile])
                    write_media([*source, combined, *jpeg], sprite_path, timeout=timeout, minimum_bytes=5001)
                break
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                if mode is None:
                    raise
                print(f"[processor] Retrying {base.name} sprite after a hardware decode error ({error})")
        temporary_meta.write_text(json.dumps({"cols": cols, "rows": rows, "frames": total_frames}), encoding="utf-8")
        temporary_meta.replace(meta_path)
        return True
    except Exception as e:
        print(f"[processor] Sprite error: {e}")
        return False
    finally:
        temporary_meta.unlink(missing_ok=True)


def cut_clips(source_path: str, clips_dir: str, highlights: list[dict], run_timestamp: str | None = None,
              *, video_start_seconds: float = 0.0) -> list[str]:
    """Cut highlight clips from the original recording using stream copy.

    No re-encoding — instant cuts from the H.264 source at native resolution (4K).
    Uses the run's recording timestamp in filename to link clips to runs.
    Returns list of clip file paths.
    """
    tag = run_timestamp or datetime.now().strftime('%Y%m%d_%H%M%S')
    if not re.fullmatch(r"[\w .-]+", tag):
        raise ValueError("Invalid run recording name")

    # Each run gets its own subfolder
    run_clips_dir = os.path.join(clips_dir, f"run_{tag}")
    os.makedirs(run_clips_dir, exist_ok=True)
    clip_paths = []
    from .review_samples import current_review_samples
    owner = current_review_samples()
    if owner is not None:
        owner.clip_samples.prime(source_path, highlights, video_start_seconds)

    for i, h in enumerate(highlights):
        checkpoint()
        try:
            clip_type = h.get("type", "highlight")
            if not isinstance(clip_type, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", clip_type):
                raise ValueError("invalid highlight type")
            ts = float(h.get("timestamp_seconds", 0))
            dur = float(h.get("duration_seconds", 12))
            if not math.isfinite(ts) or ts < 0 or not math.isfinite(dur) or dur <= 0:
                raise ValueError("invalid highlight time")
            dur = min(dur, 25)
        except (AttributeError, TypeError, ValueError, OverflowError) as error:
            print(f"[processor] Invalid highlight {i + 1}: {error}")
            continue

        # Encounter clips (pvp_kill, death, close_call, combat) timestamp the encounter start
        # — no lead-up needed. Moment clips (extraction, loot, funny) get 3s lead-up.
        encounter_types = {"pvp_kill", "death", "revive", "close_call", "combat"}
        lead_up = 0 if clip_type in encounter_types else 3
        start = max(video_start_seconds, ts - lead_up)

        filename = f"clip_{tag}_{clip_type}_{i+1}.mp4"
        clip_path = os.path.join(run_clips_dir, filename)

        # Stream copy — no re-encoding, instant cuts at the recorded resolution.
        # Source is already a hardware-encoded HEVC (default) or H.264 MP4 from the Rust recorder.
        cmd = [
            'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
            '-ss', str(start),
            '-i', source_path,
            '-t', str(dur),
            '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
            '-abort_on', 'empty_output', '-movflags', '+faststart',
        ]

        try:
            write_media(cmd, clip_path, timeout=120)
        except Exception as e:
            print(f"[processor] Clip error: {e}")
            continue
        clip_paths.append(clip_path)
        print(f"[processor] Clip saved: {filename} ({clip_type} @ {ts}s)")

        thumb_path = Path(clip_path).with_name(Path(clip_path).stem + "_thumb.jpg")
        private_poster = thumb_path.with_name(f".runlog-{uuid.uuid4().hex}.jpg")
        try:
            sheet_ready = _generate_sprite_sheet(clip_path, dur, clip_poster=private_poster,
                                                clip_source=source_path, clip_start=start)
            if sheet_ready and private_poster.is_file() and private_poster.stat().st_size:
                private_poster.replace(thumb_path)
            else:
                # A stream-copy cut near EOF can be shorter than the requested
                # highlight. In that case its first visible frame is a usable poster.
                poster_time = max(0, min(4, dur - 1))
                for seek in dict.fromkeys((poster_time, 0)):
                    try:
                        write_media(
                            ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
                             '-threads', '1', '-filter_threads', '1', '-ss', str(seek), '-i', clip_path,
                             '-frames:v', '1', '-vf', 'scale=384:-1', '-q:v', '5', '-threads', '1'],
                            thumb_path, timeout=10,
                        )
                        break
                    except (ValueError, RuntimeError):
                        if seek == 0:
                            raise
        except Exception as e:
            print(f"[video_processor] Thumbnail generation failed for clip: {e}")
        finally:
            private_poster.unlink(missing_ok=True)

    return clip_paths


# -- Database operations ----------------------------------------------------

def _get_finisher_damage(analysis: dict) -> int | None:
    """Extract the finisher's damage from damage_contributors or killed_by_damage."""
    contributors = analysis.get("damage_contributors")
    if contributors and isinstance(contributors, list):
        for c in contributors:
            if c.get("finished"):
                damage = c.get("damage")
                return int(damage) if type(damage) in (int, float) and damage == int(damage) else None
    return analysis.get("killed_by_damage")


def _build_notes(analysis: dict) -> str | None:
    """Build notes string from damage contributors. Returns None if nothing useful."""
    parts = []
    contributors = analysis.get("damage_contributors")
    if contributors and isinstance(contributors, list) and len(contributors) > 0:
        dmg_lines = []
        for c in contributors:
            tag = " (finished)" if c.get("finished") else ""
            dmg_lines.append(f"{c.get('name', '?')}: {c.get('damage', '?')} DMG{tag}")
        parts.append("Damage: " + ", ".join(dmg_lines))
    killed_by = analysis.get("killed_by")
    killed_by_weapon = analysis.get("killed_by_weapon")
    if killed_by and killed_by_weapon:
        parts.append(f"Killed by {killed_by} with {killed_by_weapon}")
    elif killed_by:
        parts.append(f"Killed by {killed_by}")
    return " | ".join(parts) if parts else None


def save_run_to_db(analysis: dict, run_date: datetime | None = None,
                   capture_source: str | None = None, existing_run_id: int | None = None) -> int | None:
    checkpoint()
    with _save_run_lock:
        return _save_run_to_db_locked(analysis, run_date, capture_source, existing_run_id)


def _save_run_to_db_locked(analysis: dict, run_date: datetime | None = None,
                           capture_source: str | None = None, existing_run_id: int | None = None) -> int | None:
    """Save accepted evidence and its associations in one transaction."""
    from .database import SessionLocal
    from .models import Run, SpawnPoint, Runner

    try:
        analysis = _validate_phase1(analysis, origin="local")
        db = SessionLocal()
        from .run_evidence import apply_analysis_to_run
        capture_source = os.path.abspath(capture_source) if capture_source else None
        if existing_run_id is not None:
            run = db.get(Run, existing_run_id)
            if run is None:
                raise ValueError("Run no longer exists")
        else:
            run = db.query(Run).filter(Run.capture_source == capture_source).first() if capture_source else None
            if run is None and capture_source:
                run = db.query(Run).filter(Run.recording_path == capture_source).first()

        if run is None:
            # Obtain the session before starting this transaction's writes.
            session_id = analysis.get("_session_id")
            if session_id is None:
                from .main import get_or_create_session
                session_id = get_or_create_session()
            run = Run(capture_source=capture_source, date=run_date or datetime.now(timezone.utc),
                      session_id=session_id)
            db.add(run)
        elif run.capture_source is None:
            run.capture_source = capture_source

        accepted = dict(analysis)
        if "starting_loadout_value" not in accepted and "loadout_value" in accepted:
            accepted["starting_loadout_value"] = accepted["loadout_value"]
        if "squad_size" not in accepted and "crew_size" in accepted:
            accepted["squad_size"] = {"Solo": 1, "Duo": 2, "Trio": 3}.get(accepted["crew_size"])
        if "killed_by_damage" not in accepted and "damage_contributors" in accepted:
            accepted["killed_by_damage"] = _get_finisher_damage(accepted)
        notes = _build_notes(accepted)
        if notes is not None:
            accepted.setdefault("notes", notes)
        overrides = run.field_overrides or {}
        if "shell_name" in analysis:
            shell_name = analysis.get("shell_name")
            runner = Runner.for_shell(db, shell_name, create="runner_id" not in overrides) if shell_name else None
            accepted["runner_id"] = runner.id if runner else None
        apply_analysis_to_run(run, accepted)

        # Coordinates describe the extracted map, never a different human-corrected map.
        COORD_THRESHOLD = 10.0
        coords = analysis.get("spawn_coordinates")
        if "spawn_point_id" in overrides:
            spawn = db.get(SpawnPoint, run.spawn_point_id) if run.spawn_point_id else None
            if spawn and (not run.map_name or spawn.map_name.casefold() != run.map_name.casefold()):
                run.spawn_point_id = None
        elif coords is not None and run.map_name and analysis.get("map_name") == run.map_name:
            coord_x, coord_y = float(coords[0]), float(coords[1])

            all_spawns = db.query(SpawnPoint).filter(
                SpawnPoint.map_name == run.map_name,
                SpawnPoint.game_coord_x.isnot(None),
                SpawnPoint.game_coord_y.isnot(None),
            ).all()

            best_match = None
            best_dist = float('inf')
            for sp in all_spawns:
                dist = ((sp.game_coord_x - coord_x) ** 2 + (sp.game_coord_y - coord_y) ** 2) ** 0.5
                if dist < best_dist:
                    best_dist = dist
                    best_match = sp

            if best_match and best_dist < COORD_THRESHOLD:
                run.spawn_point_id = best_match.id
            else:
                # Count existing uncharted spawns to offset the staging position
                uncharted_count = db.query(SpawnPoint).filter(
                    SpawnPoint.spawn_location.like("VCTR//%")
                ).count()
                # Centered in bracket: bracket at 2%, width = count*3.5+4
                total = uncharted_count + 1
                bracket_center = 2 + (total * 3.5 + 4) / 2
                staging_x = bracket_center + (uncharted_count - (total - 1) / 2) * 3.5
                staging_y = 4.5  # vertically centered in bracket

                # Name includes truncated coordinates for quick reference
                cx_short = int(round(coord_x))
                cy_short = int(round(coord_y))
                spawn_name = f"VCTR//{cx_short}:{cy_short}"

                spawn = SpawnPoint(
                    map_name=run.map_name,
                    spawn_location=spawn_name,
                    game_coord_x=coord_x,
                    game_coord_y=coord_y,
                    x=staging_x,
                    y=staging_y,
                )
                db.add(spawn)
                db.flush()
                run.spawn_point_id = spawn.id
        elif run.spawn_point_id:
            spawn = db.get(SpawnPoint, run.spawn_point_id)
            if spawn is None or not run.map_name or spawn.map_name.casefold() != run.map_name.casefold():
                run.spawn_point_id = None

        # Validated partial recordings are generated by the owned capture manifest helper.
        if analysis.get("_partial_recording_path"):
            run.recording_path = analysis["_partial_recording_path"]
        db.commit()
        db.refresh(run)
        run_id = run.id
        db.close()
        try:
            from .api.spawns import invalidate_heatmap_cache
            invalidate_heatmap_cache()
        except Exception:
            pass
        print(f"[processor] Run #{run_id} saved to database")
        return run_id
    except Exception as e:
        print(f"[processor] DB error: {e}")
        if 'db' in locals():
            db.rollback()
        return None
    finally:
        if 'db' in locals():
            db.close()


class _Phase2EvidenceChanged(Exception):
    """The generated report no longer describes the accepted scorecard."""


def update_run_phase2(run_id: int, phase2_data: dict, *, expected_fingerprint=None,
                      publish_clips=None, complete=True) -> bool:
    """Publish verified media and narrative against one current stats snapshot."""
    from .database import SessionLocal
    from .models import Run

    try:
        with SessionLocal.begin() as db:
            # All encoding and gameplay waits happen before this transaction.
            # Serialize only the final check, file renames, and report write.
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = db.get(Run, run_id, with_for_update=True)
            if run is None:
                return False
            if expected_fingerprint and _phase2_stats_fingerprint(run) != expected_fingerprint:
                raise _Phase2EvidenceChanged()
            if publish_clips is not None:
                publish_clips()
            if complete:
                overrides = run.field_overrides or {}
                if phase2_data.get("grade") and "grade" not in overrides:
                    run.grade = phase2_data["grade"]
                if phase2_data.get("summary") and "summary" not in overrides:
                    run.summary = phase2_data["summary"]
                if expected_fingerprint:
                    run.viewed = False
        return True
    except _Phase2EvidenceChanged:
        raise
    except Exception as e:
        print(f"[processor-p2] DB update error: {e}")
        return False


# -- Metrics logging --------------------------------------------------------

def _save_metrics(metrics: dict):
    """Append pipeline metrics to a JSON log file for analysis optimization."""
    from .config import _DATA_DIR

    metrics_file = os.path.join(_DATA_DIR, "sonnet_metrics.json")
    try:
        existing = []
        if os.path.exists(metrics_file):
            with open(metrics_file, 'r') as f:
                existing = json.load(f)

        existing.append(metrics)

        with open(metrics_file, 'w') as f:
            json.dump(existing, f, indent=2)

        print(f"[metrics] Logged: {metrics.get('recording')} | "
              f"video={metrics.get('video_duration_seconds', '?')}s | "
              f"analysis={metrics.get('analysis_seconds', metrics.get('phase1_analysis_seconds', '?'))}s | "
              f"total={metrics.get('total_seconds', '?')}s | "
              f"{metrics.get('status')}")
    except Exception as e:
        print(f"[metrics] Failed to save: {e}")


# -- Main pipelines --------------------------------------------------------

def _capture_manifest_evidence(analysis: dict, metadata: dict, source) -> None:
    """Retain recorder warnings and link only a valid video owned by this capture."""
    from pathlib import Path
    import math
    from .config import _DATA_DIR, _STORAGE_DIR
    from .api.settings_api import get_config_value

    warning = metadata.get("capture_warning")
    if isinstance(warning, str) and warning.strip():
        analysis.setdefault("field_evidence", {})["capture_warning"] = {
            "value": warning[:2000], "status": "observed", "severity": "warning", "confidence": None,
            "method": "recorder", "source_manifest": str(source),
        }
    partial = metadata.get("partial_recording")
    if not isinstance(partial, str) or not partial or Path(partial).name != partial:
        return
    folder = Path(source).resolve().parent
    path = (folder / partial).resolve()
    roots = [Path(_DATA_DIR).resolve(), Path(_STORAGE_DIR).resolve()]
    custom = get_config_value("storage_path")
    if custom:
        roots.append(Path(custom).resolve())
    if (path.parent != folder or path.suffix.casefold() != ".mp4" or not path.is_file()
            or not any(folder.is_relative_to(root) for root in roots)):
        return
    duration = _get_video_duration(str(path)) if path.stat().st_size > 0 else None
    if duration is not None and math.isfinite(duration) and duration > 0 and _get_video_resolution(str(path)):
        analysis["_partial_recording_path"] = str(path)
        analysis.setdefault("field_evidence", {})["recording_path"] = {
            "value": str(path), "status": "partial", "confidence": None,
            "method": "recorder", "source_manifest": str(source),
        }


def process_saved_evidence(capture_source: str, run_id: int, on_phase=None) -> dict:
    """Re-read existing screenshots using current rules and retain human corrections."""
    if on_phase:
        on_phase("analyzing_stats")
    from pathlib import Path
    from .alpha.hybrid_router import HybridRouter
    from .api.settings_api import get_config_value
    from .database import SessionLocal
    from .models import Run

    with SessionLocal() as db:
        run = db.get(Run, run_id)
        if run is None:
            raise ValueError("Run no longer exists")
        run_date, capture_mode, session_id = run.date, run.capture_mode, run.session_id
    router = HybridRouter(mode=get_config_value("processor_mode") or "alpha", allow_heavy_ocr=False)
    analysis = _validate_phase1(router.process_run(Path(capture_source).parent / "screenshots", video_path=None), origin="local")
    analysis.update(capture_mode=capture_mode, _session_id=session_id)
    if capture_mode == "stats" and Path(capture_source).is_file():
        metadata = json.loads(Path(capture_source).read_text(encoding="utf-8"))
        _capture_manifest_evidence(analysis, metadata, Path(capture_source).resolve())
    if on_phase:
        on_phase("saving")
    saved_id = save_run_to_db(analysis, run_date=run_date, capture_source=capture_source, existing_run_id=run_id)
    if saved_id is None:
        raise RuntimeError("Could not save reprocessed evidence")
    return {"status": "success", "run_id": saved_id, "analysis": analysis, "clips": []}


def process_stats_capture(manifest_path: str, on_phase=None) -> dict:
    """Extract screenshot evidence without starting a video decoder."""
    if on_phase:
        on_phase("analyzing_stats")
    from pathlib import Path
    from .alpha.hybrid_router import HybridRouter
    from .api.settings_api import get_config_value
    from .game_profiles import get_game_profile

    source = Path(manifest_path).resolve()
    metadata = json.loads(source.read_text(encoding="utf-8"))
    profile = get_game_profile(metadata.get("game_id", "marathon"))
    if metadata.get("state") != "complete":
        raise ValueError("Screenshot capture has not finished")
    mode = get_config_value("processor_mode") or "alpha"
    analysis = _validate_phase1(HybridRouter(mode=mode, allow_heavy_ocr=False).process_run(
        source.parent / "screenshots", video_path=None), origin="local")
    analysis.update({
        "game_id": profile["id"],
        "capture_mode": "stats",
        "_session_id": metadata.get("session_id"),
    })
    analysis.setdefault("profile_version", get_game_profile()["version"])
    screenshots_metadata = source.parent / "screenshots" / "metadata.json"
    if screenshots_metadata.is_file():
        captured = json.loads(screenshots_metadata.read_text(encoding="utf-8"))
        for field in ("map_name", "map_variant", "is_ranked", "squad_size", "crew_size"):
            if captured.get(field) is not None and analysis.get(field) is None:
                analysis[field] = captured[field]
    if not analysis.get("map_name") and metadata.get("map_name"):
        analysis["map_name"] = metadata["map_name"]
    _capture_manifest_evidence(analysis, metadata, source)
    if on_phase:
        on_phase("saving")
    started = datetime.fromisoformat(metadata["started_at"])
    run_id = save_run_to_db(analysis, run_date=started, capture_source=str(source))
    if run_id is None:
        raise RuntimeError("Could not save screenshot capture")
    return {"status": "success", "run_id": run_id, "analysis": analysis, "clips": []}


def process_recording(recording_path: str, clips_dir: str, on_phase=None) -> dict:
    """Phase 1 pipeline: extract frames -> analyze stats -> save to DB.

    Returns a result dict with status and run_id.
    on_phase: optional callback(phase_name) for UI progress tracking.
    """
    def phase(name, detail=None):
        if on_phase:
            on_phase(name, detail=detail)

    result = {
        "status": "error",
        "recording": recording_path,
        "analysis": None,
        "clips": [],
        "run_id": None,
    }

    if not os.path.exists(recording_path):
        print(f"[processor] File not found: {recording_path}")
        return result

    file_size_mb = os.path.getsize(recording_path) / (1024 * 1024)
    print(f"[processor] Processing: {recording_path} ({file_size_mb:.0f}MB)")

    # Metrics tracking
    pipeline_start = time.time()
    metrics = {
        "recording": os.path.basename(recording_path),
        "file_size_mb": round(file_size_mb, 1),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }

    # Get video duration
    checkpoint()
    video_duration = _get_video_duration(recording_path)
    if video_duration:
        metrics["video_duration_seconds"] = round(video_duration, 1)

    # Get resolution
    checkpoint()
    try:
        probe = run_media(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'stream=width,height',
             '-of', 'csv=p=0', recording_path],
            text=True, timeout=10,
        )
        wh = probe.stdout.strip().split(',')
        if len(wh) >= 2:
            metrics["resolution"] = f"{wh[0]}x{wh[1]}"
    except Exception as e:
        print(f"[video_processor] Failed to detect video resolution: {e}")

    # Extract run timestamp from recording filename
    rec_basename = os.path.basename(recording_path).replace(".mp4", "").replace("run_", "")
    try:
        run_date = datetime.strptime(rec_basename, "%Y%m%d_%H%M%S")
    except ValueError:
        run_date = None

    analysis = None

    # -- Check for OCR screenshots -----------------------------------------
    rec_name = os.path.basename(recording_path).replace(".mp4", "")
    run_screenshots = os.path.join(clips_dir, rec_name, "screenshots")
    deploy_jpg = os.path.join(run_screenshots, "deploy.jpg")
    readyup_jpg = os.path.join(run_screenshots, "readyup.jpg")
    endgame_marker = recording_path + ".endgame"

    has_readyup = os.path.exists(readyup_jpg) or any(
        os.path.exists(os.path.join(run_screenshots, f"readyup_{i}.jpg")) for i in range(1, 4)
    )
    has_deploy = os.path.exists(deploy_jpg) or any(
        os.path.exists(os.path.join(run_screenshots, f"deploy_{i}.jpg")) for i in range(1, 4)
    )
    has_screenshots = has_deploy or has_readyup or bool(glob_mod.glob(os.path.join(run_screenshots, "stats*.jpg")))

    # Read run metadata (ranked flag, etc.)
    _run_metadata = {}
    _metadata_path = os.path.join(run_screenshots, "metadata.json")
    if os.path.exists(_metadata_path):
        try:
            import json as _json
            _run_metadata = _json.load(open(_metadata_path))
            print(f"[processor] Run metadata: {_run_metadata}")
        except Exception as e:
            print(f"[video_processor] Failed to load run metadata JSON: {e}")

    # Read endgame timestamp if available
    endgame_ts = None
    if os.path.exists(endgame_marker):
        try:
            endgame_ts = float(open(endgame_marker).read().strip())
            print(f"[processor] Endgame timestamp: {endgame_ts:.1f}s")
        except Exception as e:
            print(f"[video_processor] Failed to read endgame timestamp: {e}")

    # -- Try Phase 1: screenshot-based or frame extraction -----------------
    if video_duration:
        frames_dir = recording_path.replace(".mp4", "_frames")
        try:
            # Determine processor mode (alpha / hybrid / claude) before doing
            # any ffmpeg work. Alpha and hybrid P1 can read direct OCR
            # screenshots, so they should not extract video frames in the
            # menu-fast lane unless they later fall back to Claude.
            _processor_mode = "alpha"
            try:
                from .api.settings_api import get_config_value
                _processor_mode = get_config_value("processor_mode") or "alpha"
            except Exception:
                pass

            phase("extracting_frames")
            checkpoint()
            t0 = time.time()

            _cloud_api = _processor_mode == "claude" and ai_client.prefer_api()
            skip_frame_extract = has_screenshots and (_processor_mode in ("alpha", "hybrid") or _cloud_api)

            if skip_frame_extract:
                os.makedirs(frames_dir, exist_ok=True)
                print("[processor] Screenshot pipeline: skipping P1 frame extraction for local mode")
                metrics["frame_extraction_seconds"] = 0.0
            elif has_screenshots:
                # NEW PIPELINE: screenshots + targeted end frame extraction
                end_start = endgame_ts if endgame_ts else max(0, video_duration - 60)
                print(f"[processor] Screenshot pipeline: deploy={'Y' if os.path.exists(deploy_jpg) else 'N'} "
                      f"readyup={'Y' if os.path.exists(readyup_jpg) else 'N'} "
                      f"endgame={'%.1fs' % endgame_ts if endgame_ts else 'N/A (using last 60s)'}")
                os.makedirs(frames_dir, exist_ok=True)
                # Extract end frames at native 4K resolution, 1fps for manageable count
                end_duration = video_duration - end_start
                if end_duration > 0:
                    end_cmd = [
                        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
                        '-ss', str(end_start),
                        '-i', recording_path,
                        '-t', str(min(end_duration, 90)),  # Cap at 90s
                        '-vf', 'fps=1',  # 1fps at native 4K — ~90 frames max
                        '-q:v', '2',
                        os.path.join(frames_dir, 'end_%04d.jpg'),
                    ]
                    _extract_frame_batch(end_cmd, timeout=180)
                metrics["frame_extraction_seconds"] = round(time.time() - t0, 1)
            else:
                # FALLBACK: full frame extraction (no screenshots available)
                print("[processor] No screenshots — using full frame extraction")
                extract_key_frames(recording_path, frames_dir, video_duration)
                metrics["frame_extraction_seconds"] = round(time.time() - t0, 1)

            phase("analyzing_stats")
            checkpoint()
            t0 = time.time()

            analysis = None

            if _processor_mode in ("alpha", "hybrid") and has_screenshots:
                _mode_label = "ALPHA" if _processor_mode == "alpha" else "HYBRID"
                print(f"[processor] {_mode_label} MODE — using local processor")
                try:
                    from pathlib import Path
                    from .alpha.hybrid_router import HybridRouter
                    _router = HybridRouter(mode=_processor_mode)
                    # process_run handles alpha-only, hybrid confidence gating,
                    # and Claude fallback for low-confidence fields internally
                    analysis = _validate_phase1(_router.process_run(
                        Path(os.path.dirname(deploy_jpg)), video_path=None
                    ), origin="local")
                    analysis.setdefault("loading_screen_found", has_deploy)
                    analysis.setdefault("stats_tab_found", analysis.get("stats_tab_found", False))
                    analysis.setdefault("loadout_tab_found", analysis.get("loadout_tab_found", False))
                    print(f"[processor] {_mode_label} routing: {analysis.get('_routing', 'alpha')}")
                except Exception as e:
                    if _processor_mode == "alpha":
                        raise RuntimeError(f"Local processing failed: {e}") from e
                    print(f"[processor] Local Phase 1 failed ({e}), falling back to Claude")
                    _processor_mode = "claude"
                    analysis = None

            if _processor_mode == "claude" or analysis is None:
                checkpoint()
                _cloud_api = ai_client.prefer_api()
                if has_screenshots and not _cloud_api and not _get_frame_paths(frames_dir):
                    # Local mode failed or cloud mode was selected. Extract the
                    # end window now, instead of paying this cost for every
                    # successful Alpha P1 run.
                    end_start = endgame_ts if endgame_ts else max(0, video_duration - 60)
                    end_duration = video_duration - end_start
                    if end_duration > 0:
                        os.makedirs(frames_dir, exist_ok=True)
                        _extract_frame_batch(
                            ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
                             '-ss', str(end_start), '-i', recording_path,
                             '-t', str(min(end_duration, 90)),
                             '-vf', 'fps=1', '-q:v', '2',
                             os.path.join(frames_dir, 'end_%04d.jpg')],
                            timeout=180,
                        )
                if _cloud_api:
                    from pathlib import Path
                    from .alpha.hybrid_router import HybridRouter
                    analysis = _validate_phase1(HybridRouter(mode="claude", allow_heavy_ocr=False).process_run(
                        Path(run_screenshots if has_screenshots else frames_dir), video_path=None
                    ), origin="local")
                elif has_screenshots:
                    # Claude: two-call analysis with screenshots
                    analysis = _validate_phase1(_analyze_with_screenshots(
                        deploy_jpg, readyup_jpg, frames_dir
                    ))
                else:
                    # Fallback: old frame-based analysis
                    analysis = _validate_phase1(analyze_frames_phase1(frames_dir))

                # Retry with expanded windows if key screens not found (fallback only)
                if not has_screenshots and not _cloud_api:
                    analysis = _maybe_expand_and_retry(
                        analysis, recording_path, frames_dir, video_duration
                    )

            metrics["phase1_analysis_seconds"] = round(time.time() - t0, 1)

            print(f"[processor] Phase 1 result: {analysis.get('map_name')} | "
                  f"{'SURVIVED' if analysis.get('survived') else 'DIED'} | "
                  f"{analysis.get('kills', 0)} kills | "
                  f"loading={'Y' if analysis.get('loading_screen_found') else 'N'} "
                  f"stats={'Y' if analysis.get('stats_tab_found') else 'N'}")

        except Exception as e:
            import traceback
            error_detail = str(e)[:200]
            print(f"[processor] Phase 1 failed: {error_detail}")
            print(f"[processor] Phase 1 traceback:\n{traceback.format_exc()}")

            # Log to file for debugging
            try:
                log_path = os.path.join(os.path.dirname(recording_path), "phase1_errors.log")
                with open(log_path, "a") as f:
                    f.write(f"\n--- {datetime.now().isoformat()} | {os.path.basename(recording_path)} ---\n")
                    f.write(traceback.format_exc())
                    f.write("\n")
            except Exception as e:
                print(f"[video_processor] Failed to write Phase 1 error log: {e}")

            phase("phase1_failed", detail=error_detail)
            metrics["status"] = "error"
            metrics["error"] = error_detail
            _save_metrics(metrics)
            return result
        finally:
            if os.path.isdir(frames_dir):
                shutil.rmtree(frames_dir, ignore_errors=True)
    else:
        print("[processor] Could not determine video duration")
        phase("phase1_failed", detail="Could not read video duration")
        metrics["status"] = "error"
        metrics["error"] = "Could not read video duration"
        _save_metrics(metrics)
        return result

    if not analysis:
        return result

    result["analysis"] = analysis

    # Merge authoritative deployment metadata into analysis.
    if _run_metadata:
        if _run_metadata.get("is_ranked") and not analysis.get("is_ranked"):
            analysis["is_ranked"] = True
        if _run_metadata.get("map_name") and not analysis.get("map_name"):
            analysis["map_name"] = _run_metadata["map_name"]
        if _run_metadata.get("map_variant") in ("Day", "Night"):
            analysis["map_variant"] = _run_metadata["map_variant"]
        if _run_metadata.get("squad_size") in (1, 2, 3):
            analysis["squad_size"] = _run_metadata["squad_size"]
            analysis["crew_size"] = {
                1: "Solo",
                2: "Duo",
                3: "Trio",
            }[_run_metadata["squad_size"]]

    # Inject session ID from .session marker into analysis for save_run_to_db
    _session_marker = recording_path + ".session"
    if os.path.exists(_session_marker):
        try:
            analysis["_session_id"] = int(open(_session_marker).read().strip())
        except Exception as e:
            print(f"[video_processor] Failed to read session marker: {e}")

    # -- Save to database --------------------------------------------------
    phase("saving")
    analysis.setdefault("capture_mode", "video")
    run_id = save_run_to_db(analysis, run_date=run_date, capture_source=recording_path)
    result["run_id"] = run_id
    if run_id is None:
        phase("phase1_failed", detail="Could not save extracted run")
        return result

    # Metrics
    metrics["total_seconds"] = round(time.time() - pipeline_start, 1)
    metrics["status"] = "phase1_done"
    metrics["run_id"] = run_id
    metrics["clips_count"] = len(result.get("clips", []))
    metrics["map"] = analysis.get("map_name")
    metrics["map_variant"] = analysis.get("map_variant")
    metrics["grade"] = analysis.get("grade")
    _save_metrics(metrics)

    result["status"] = "success"
    return result


def _publish_highlight_batch(staged_clips, destination: Path, rollback: ExitStack):
    """Expose gallery assets only after their original scorecard is verified."""
    if not staged_clips:
        return
    destination.mkdir(parents=True, exist_ok=True)
    for path in staged_clips:
        video = Path(path)
        if not video.is_file():
            raise FileNotFoundError(video)
        assets = [video.with_name(video.stem + suffix)
                  for suffix in ("_thumb.jpg", "_sprite.jpg", "_sprite.json")]
        for asset in [*assets, video]:
            public = destination / asset.name
            if public.exists():
                backup = asset.with_name(".previous-" + asset.name)
                public.replace(backup)
                rollback.callback(backup.replace, public)
            elif asset.exists():
                rollback.callback(public.unlink, missing_ok=True)
            if asset.exists():
                asset.replace(public)


def process_recording_phase2(
    recording_path: str, clips_dir: str, run_id: int, on_phase=None
) -> dict:
    """Analyze the completed recording and publish highlights against its accepted stats."""
    def phase(name, detail=None):
        checkpoint()
        if on_phase:
            on_phase(name, detail=detail)

    result = {
        "status": "error",
        "clips": [],
    }

    rec_basename = os.path.basename(recording_path).replace(".mp4", "").replace("run_", "")
    pipeline_start = time.time()

    # All media mutations happen in P2 before timestamps are interpreted. The
    # source remains the stable identity used by retries and completion markers.
    canonical_path = os.path.abspath(recording_path)
    phase("analyzing_gameplay", detail="Preparing recording and aligning game audio")
    try:
        recording_path = _prepare_recording_media(canonical_path)
        checkpoint()
        result["recording_path"] = recording_path
        from .database import SessionLocal
        from .models import Run
        with SessionLocal() as db:
            run_row = db.query(Run).filter(Run.id == run_id).first()
            if run_row is None:
                result["error"] = "Run no longer exists"
                return result
            stats_fingerprint = _phase2_stats_fingerprint(run_row)
            p1_stats = {field: getattr(run_row, field) for field in (
                "runner_eliminations", "combatant_eliminations", "survived", "kills",
                "crew_revives", "duration_seconds", "loot_value_total", "map_name",
            )}
            if run_row.capture_source is None:
                run_row.capture_source = canonical_path
            run_row.recording_path = recording_path
            db.commit()
    except Exception as error:
        from .recording_media import AudioFinalizationPending
        result["status"] = "awaiting_audio" if isinstance(error, AudioFinalizationPending) else "error"
        result["error"] = str(error)
        return result

    # Analyze video for narrative
    phase("analyzing_gameplay")
    t0 = time.time()
    phase2_data = None
    video_start_seconds = 0.0

    # Determine processor mode
    _processor_mode = "alpha"
    try:
        from .api.settings_api import get_config_value
        _processor_mode = get_config_value("processor_mode") or "alpha"
    except Exception:
        pass

    if _processor_mode in ("alpha", "hybrid"):
        _mode_label = "ALPHA" if _processor_mode == "alpha" else "HYBRID"
        print(f"[processor-p2] {_mode_label} MODE — using local highlight detection")
        try:
            from .alpha.processor import AlphaProcessor
            checkpoint()
            _alpha = AlphaProcessor()
            phase2_data = _alpha.process_phase2(
                p1_stats,
                video_path=recording_path,
                audio_path=None,
            )
            if phase2_data.get("highlights"):
                # Local HUD and audio events share a clock starting with the
                # first video frame. FFmpeg input seeks and the player use the
                # container clock, which can include audio before the video.
                video_start_seconds = video_playback_start(recording_path)
                if video_start_seconds:
                    phase2_data = {**phase2_data, "highlights": [
                        {**event, "timestamp_seconds": event["timestamp_seconds"] + video_start_seconds}
                        for event in phase2_data["highlights"]
                    ]}
            print(f"[processor-p2] {_mode_label} Phase 2 took {time.time() - t0:.0f}s, "
                  f"grade={phase2_data.get('grade')}, "
                  f"{len(phase2_data.get('highlights', []))} highlights")
        except Exception as e:
            if _processor_mode == "alpha":
                result["error"] = f"Local Phase 2 failed: {e}"
                return result
            print(f"[processor-p2] Local Phase 2 failed ({e}), falling back to Claude")
            _processor_mode = "claude"
            phase2_data = None

    if _processor_mode == "claude" or phase2_data is None:
        video_start_seconds = 0.0
        try:
            checkpoint()
            phase2_data = analyze_video_phase2(recording_path, run_id=run_id)
            print(f"[processor-p2] Phase 2 analysis took {time.time() - t0:.0f}s, "
                  f"grade={phase2_data.get('grade')}")
        except Exception as e:
            import traceback
            print(f"[processor-p2] Phase 2 analysis failed: {e}")
            print(f"[processor-p2] Traceback:\n{traceback.format_exc()}")
            try:
                log_path = os.path.join(os.path.dirname(recording_path), "phase2_errors.log")
                with open(log_path, "a") as f:
                    from datetime import datetime as _dt
                    f.write(f"\n--- {_dt.now().isoformat()} | run #{run_id} | {os.path.basename(recording_path)} ---\n")
                    f.write(traceback.format_exc())
                    f.write("\n")
            except Exception:
                pass
            result["status"] = "phase2_failed"
            return result

    # A correction/re-read during analysis invalidates the report's assumptions.
    # Retry against the new accepted stats instead of caching a stale narrative.
    checkpoint()
    with SessionLocal() as db:
        run_row = db.get(Run, run_id)
        if run_row is None:
            result["error"] = "Run no longer exists"
            return result
        if _phase2_stats_fingerprint(run_row) != stats_fingerprint:
            result.update(status="stats_changed", error="Stats changed during analysis; retrying with current evidence")
            return result

    phase("cutting_clips")
    highlights = phase2_data.get("highlights", [])
    destination = Path(clips_dir) / f"run_{rec_basename}"
    with ExitStack() as workspace:
        staged = []
        if highlights:
            Path(clips_dir).mkdir(parents=True, exist_ok=True)
            staging = workspace.enter_context(TemporaryDirectory(prefix=".runlog-highlights-", dir=clips_dir))
            staged = cut_clips(recording_path, staging, highlights, run_timestamp=rec_basename,
                               video_start_seconds=video_start_seconds)

        # A match can keep a cut parked long enough for the user to correct the
        # scorecard. Recheck inside the write transaction before exposing media.
        checkpoint()
        complete = len(staged) == len(highlights)
        with ExitStack() as rollback:
            try:
                saved = update_run_phase2(
                    run_id, phase2_data, expected_fingerprint=stats_fingerprint, complete=complete,
                    publish_clips=lambda: _publish_highlight_batch(staged, destination, rollback),
                )
            except _Phase2EvidenceChanged:
                result.update(status="stats_changed", error="Stats changed while cutting highlights; retrying with current evidence")
                return result
            if not saved:
                result["error"] = "Could not publish Phase 2 analysis"
                return result
            rollback.pop_all()
        result["clips"] = [str(destination / Path(path).name) for path in staged]
    if result["clips"]:
        try:
            from .api.capture_api import invalidate_clips_cache
            invalidate_clips_cache()
        except Exception:
            pass
    if not complete:
        result["error"] = f"Created {len(staged)} of {len(highlights)} highlight clips"
        return result

    marker = canonical_path + ".p2done"
    with open(marker + ".tmp", "w", encoding="utf-8") as stream:
        json.dump({"run_id": run_id, "recording_path": recording_path, "stats_fingerprint": stats_fingerprint,
                   "completed_at": datetime.now(timezone.utc).isoformat()}, stream)
    os.replace(marker + ".tmp", marker)
    result["status"] = "success"
    print(f"[processor-p2] Phase 2 complete in {time.time() - pipeline_start:.0f}s")
    return result
