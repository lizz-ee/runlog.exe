"""
Video Processor -- Two-phase analysis pipeline for Marathon run recordings.

Phase 1 (Stats, ~1-2 min):
  1. Extract key frames from start (lobby/loading) and end (post-match) of video
  2. Send frames as images to Sonnet API for accurate stat extraction
  3. Save run to database immediately -- stats appear in app fast

Phase 2 (Story + Clips, ~10 min):
  1. Compress full video to 2K
  2. Send to CLI for narrative analysis (grade, summary, highlights)
  3. Update existing run with narrative data (never overwrites Phase 1 stats)
  4. Cut highlight clips from original 4K video

Fallback: If Phase 1 fails, falls back to legacy single-pass video analysis.
"""

import base64
import glob as glob_mod
import json
import os
import shutil
import subprocess
import time
from datetime import datetime

from .config import settings


def _get_model_config():
    """Get configured model names for API and CLI."""
    try:
        from .api.settings_api import get_config_value
        model = get_config_value("model") or "sonnet"
    except Exception:
        model = "sonnet"
    if model == "haiku":
        return {"api": "claude-haiku-4-5-20251001", "cli": "haiku"}
    return {"api": "claude-sonnet-4-6", "cli": "sonnet"}


# -- Frame extraction settings (easy to tune) -------------------------------
FRAME_RESOLUTION = 3840       # long edge px — native 4K for legible stats/text in screenshots
FRAME_DURATION_START = 90     # seconds from start (loading screen can be 0-90s depending on session spawn wait)
FRAME_FPS_START = 0.5         # deployment loading screen — static, 0.5fps is plenty (~45 frames)
FRAME_FPS_END = 5             # post-match tabs — flip fast, need higher fps


# -- (Old PHASE1_PROMPT removed — split into Call 1 prompt (inline in _analyze_with_screenshots)
# -- and PHASE1_CALL2_PROMPT (end-of-run frames) below) ----------------------


# -- Phase 1 Call 2 prompt (end-of-run frames — stats, death, loot) -----------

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

Analyze the gameplay and provide:
1. A performance GRADE
2. A narrative SUMMARY of the run
3. HIGHLIGHT timestamps for clip cutting

Return ONLY valid JSON:
{
  "grade": "S, A, B, C, D, or F — YOUR rating based on the criteria below",
  "summary": "A narrative story of this run written in second person (you). Scale length to match the run: F/D grade or under 3 min = 1-2 sentences (quick death, not much to say); C grade or 3-5 min = 1 short paragraph; B grade or 5-10 min = 1-2 paragraphs; A/S grade or 10+ min = 2-4 paragraphs (full story treatment). Describe the flow like a sports commentator recap — the drop, key fights, turning points, and how it ended. Make it engaging and specific.",
  "highlights": [
    {
      "timestamp_seconds": number (seconds from start of video — see TIMESTAMP RULES below for what this should point to),
      "duration_seconds": number (see DURATION RULES below),
      "type": "pvp_kill" or "combat" or "death" or "revive" or "close_call" or "extraction" or "loot" or "funny",
      "description": "What makes this moment exciting — be specific"
    }
  ]
}

GRADING CRITERIA — Marathon is an EXTRACTION shooter. Survival and loot matter MORE than kills.
Weight: Survival (35%) > Runner Kills (25%) > Loot (15%) > Revives (10%) > PvE Kills (5%) > Base (10%)

- S: Extracted with high loot ($3k+), runner kills, long run (10+ min), clean execution. OR extracted with exceptional loot ($5k+) even without kills. The best of the best.
- A: Extracted with good loot ($1k+), some kills, solid play. OR survived a long dangerous run (10+ min) with smart play and good loot even if kills were low. Squad revives boost this grade.
- B: Extracted with modest loot, or died mid-run but put up a real fight — runner kills, extended combat, decent loot before dying. A respectable effort.
- C: Extracted quickly with minimal loot and no kills (in and out, nothing notable). OR died in an average firefight without much impact. Forgettable run.
- D: Died relatively quickly with little to show — few kills, low loot, short run (under 3 minutes).
- F: Died almost immediately (under 1 minute), no kills, no loot. Nothing happened.

MARATHON HUD GUIDE — use these visual cues to identify events:
- **TIMER**: Top-left corner, red pill showing remaining time (e.g. "1:56", "20:07"). Counts down.
- **COMPASS**: Top-center bar with cardinal directions (N, NE, E, etc.) and location name below (e.g. "STATION", "NORTH RELAY", "HAULER").
- **OBJECTIVES**: Top-right panel, "IN A SINGLE RUN" header with checklist (checkmarks = complete). Shows "Defeat UESC Commanders", "Defeat Runners", etc.
- **SQUAD LIST**: Left side, vertical list of squad member gamertags with shell icons and status indicators. Pink/magenta icon = downed teammate. Green checkmark circle = EXFILTRATED status.
- **HEALTH BAR**: Bottom-left, horizontal bar. Green = healthy, depleting = taking damage. When critically low, screen edges flash red (damage vignette).
- **WEAPON HUD**: Bottom-center, shows current weapon icon + ammo count (e.g. "25 | 148"). Three ability icons (square icons with keybinds F, G, V).
- **MINIMAP**: Not always visible. When present, bottom-right area.
- **CROSSHAIR**: Center screen, small white cross. WHITE FLASH on crosshair = dealing damage (hit markers). Red crosshair or red X = headshot indicator.
- **KILL FEED**: Top-left area (near timer), brief text messages when kills happen. Format: "[PlayerName] eliminated [TargetName]". Runner names have #numbers (e.g. "runner#0001"). UESC enemies are NPCs (e.g. "UESC Recruit", "UESC Ghost").
- **DAMAGE VIGNETTE**: Red overlay on screen edges when taking damage. More red = more damage.
- **DEATH SCREEN**: Full black screen with "NEURAL LINK SEVERED" text, killer info widget on right showing finisher name + damage + all contributors.
- **//RUN_COMPLETE**: Bright yellow/green banner, full-screen overlay on black background. Appears when the run ends (extraction timer expires or all crew extracts).
- **EXTRACTION UI**: At extraction points — "MATTER TRANSFER IN" + countdown timer in red/pink bar at top-center. Player model starts glowing/phasing.
- **INVENTORY SCREEN**: Full-screen overlay with weapons, backpack grid, equipment. "LOADOUT VALUE" shown at top. This is a MENU, not gameplay — NEVER clip this.
- **LOOT INTERACTION**: Small UI popup when near lootable items. Purple/gold rarity items have colored borders and are notable.

HIGHLIGHT RULES:

PRIORITY ORDER: pvp_kill > death > revive > close_call > extraction > combat > loot > funny.

1. MANDATORY clips — ALWAYS include if they happen:
   - Every PVP KILL (runner kill) — NEVER skip a runner kill, these are the most valuable clips
   - The DEATH moment — if the player died, ALWAYS clip it
   - Every REVIVE — if the player revived a teammate, ALWAYS clip it
   - The EXTRACTION — if the player extracted, ALWAYS clip the extraction sequence
   You are guaranteed at least one of death or extraction every run, plus at least one other notable moment from gameplay. After mandatory clips, include ALL other notable combat moments, close calls, and loot finds. No hard cap — if a long run has 8 great moments, clip all 8. Short runs (under 3 min) will naturally have 2-3 clips. Long runs (10+ min) may have 5-10+. Quality still matters — don't clip filler.

2. VISUAL VERIFICATION — For each highlight, you MUST describe what is ON SCREEN at that exact timestamp in the "description" field. If you see a menu, inventory, loadout screen, stats screen, loading screen, solid color screen, or the player staring at a wall/floor/empty room — DO NOT include it. Only clip frames showing active gameplay with visible action.

3. CLIP TYPES (in priority order):
   - "pvp_kill": Player kills another RUNNER (human player). ALWAYS include if it happens. Kill feed shows names with # tags. If two PvP kills happen within 20 seconds, COMBINE them into one longer clip. NPC/AI kills are NOT pvp_kills. IMPORTANT: Capture the FULL ENCOUNTER — from when the fight starts (first shots fired, enemy spotted) through the kill. Do NOT just clip the final kill shot.
   - "death": The FULL encounter that led to the player's death — from when the fight/engagement STARTS through to the NEURAL LINK SEVERED screen. Include ALL the combat leading up to the death, not just the final hit. If there was a 15-second firefight before dying, the clip should cover the entire firefight.
   - "revive": Player revives a downed teammate. ALWAYS include if it happens. Show the approach to the downed teammate and the full revive animation.
   - "close_call": Player nearly dies but survives — visible low health, clutch heal, narrow escape. Must show ACTUAL danger on screen (health bar critical, damage effects). NOTE: If the player dies shortly after a "close call" moment, that is a DEATH clip, not a close_call. Do not split one encounter into close_call + death.
   - "extraction": The extraction countdown and escape sequence. Duration 10-15s.
   - "combat": Extended firefight with enemies VISIBLE on screen — the player must be ACTIVELY SHOOTING and enemies must be VISIBLE (muzzle flash, hit markers, enemy models on screen). The player simply running, walking, or traversing the map is NOT combat, even if in a dangerous area. There must be actual gunfire exchange.
   - "loot": ONLY clip if you see a PURPLE or GOLD rarity item being picked up, or a locked crate being opened with a visible animation. Routine pickups and gray/green items are NOT highlights.
   - "funny": Unusual, unexpected, or humorous events. Duration varies.

4. TIMESTAMP RULES — different clip types need different timestamp strategies:
   - **Encounter clips** (pvp_kill, death, close_call, combat): Set timestamp_seconds to when the ENCOUNTER BEGINS — the first shots fired, first enemy contact, the start of the engagement. NOT the kill shot or death moment. The clip should capture the full fight from start to finish.
   - **Moment clips** (extraction, loot, funny): Set timestamp_seconds to the exact moment of the event. The system adds 3 seconds of lead-up automatically.

5. DURATION — these are SHORT highlight clips, not full replays. Keep them punchy:
   - pvp_kill: 8-15s. First contact through kill + 2s after. MAX 20s.
   - death: 8-15s. First enemy contact through death screen. MAX 20s.
   - revive: 6-10s. Approach + revive animation. MAX 15s.
   - close_call: 8-15s. Start of danger through survival. MAX 20s.
   - combat: 10-20s. The best part of the firefight, not the entire thing. MAX 25s.
   - extraction: 10-15s. Countdown and exfil confirmation. MAX 20s.
   - loot: 5-8s. Pickup animation + item reveal. MAX 10s.
   - funny: 5-12s. Setup + payoff. MAX 15s.
   If the action is longer, clip the BEST PART, not all of it. Highlight clips should be fast and exciting.

6. NEVER CLIP THESE:
   - Inventory, menu, loadout, or map screens
   - Post-match stats screens (ELIMINATED / EXFILTRATED results)
   - Player walking, running, crouching, or traversing the map with no enemies visible and no shots being fired — this is NOT combat, it is traversal
   - Solid red/black/blue screens (death transitions, loading)
   - Any moment where no enemies, combat effects, or events are visible
   - Looting containers or picking up common items (gray/green/blue) without enemy contact

7. SPACING: Clips must be at least 30 seconds apart. If two exciting moments happen within 30 seconds, combine them into one longer clip or pick the better one.

8. COMBINING KILLS: If the player gets multiple PvP kills within 20 seconds, make ONE clip that covers the entire multi-kill sequence. Title it "pvp_kill" and note "double kill" or "triple kill" in description.

9. OVERLAPPING TYPES — when one encounter leads into another, make ONE clip with the HIGHEST PRIORITY type:
   - Combat that ends in a PvP kill = ONE "pvp_kill" clip covering the full firefight through the kill.
   - Combat that ends in the player's death = ONE "death" clip covering the full fight through NEURAL LINK SEVERED.
   - Close call that leads directly into a kill = ONE "pvp_kill" clip.
   - Close call followed immediately by death = ONE "death" clip.
   Do NOT split a continuous encounter into separate clips. One fight = one clip, typed by how it ends.

Return ONLY valid JSON, no markdown fences, no explanation."""


# -- Legacy prompt (full single-pass analysis, fallback) --------------------

VIDEO_PROMPT = """You are analyzing a recorded gameplay video from Marathon (Bungie 2026 extraction shooter).

Analyze the ENTIRE video carefully. The video covers one complete run from lobby to end.

The video recording starts at deployment — lobby, contract briefing, and loading screen are NOT in the video (those are captured separately as screenshots). The video contains:
1. **GAMEPLAY** - First-person shooter gameplay. Player loots, fights enemies (Combatants/AI and Runners/players), explores
2. **DEATH** - Screen showing who killed the player and with what weapon, OR
3. **EXTRACTION** - Player reaches extraction point and escapes with loot
4. **POST-MATCH SCREENS** - Three tabs that ALWAYS appear at the end, back-to-back. These are the GROUND TRUTH — data from these screens OVERRIDES any estimates from gameplay. You MUST check the last 30 seconds of the video for these:
   - **STATS tab** (appears FIRST): Shows character model, "EXFILTRATED" or death status, "Combatant Eliminations" (PvE kills), "Runner Eliminations" (PvP kills), "Crew Revives", "Inventory Value" (THIS IS THE LOOT VALUE), and "Run Time" (MM:SS). USE THESE EXACT NUMBERS.
   - **PROGRESS tab** (appears SECOND): Shows season level, faction ranks (CyAc, NLI, Traxus, etc.), contract completion. Less important for stats.
   - **LOADOUT tab** (appears THIRD): Shows weapons extracted, backpack items (e.g. "7/16"), items retained/transmuted/auto-sold/auto-vaulted, "Wallet Balance" at bottom with gain (e.g. "(+480) 64,941"), and "Report Summary: Exfil Successful".

Extract ALL of this information from the video:

{
  "map_name": "Perimeter" or "Outpost" or "Dire Marsh" or "Cryo Archive" or null,
  "shell_name": "name of the Shell (character class) visible in lobby, e.g. Triage, Warlock, etc." or null,
  "player_gamertag": "the local player's gamertag/username. In the squad display, the local player is ALWAYS the CENTER member. Extract their gamertag exactly as shown." or null,
  "squad_members": ["list", "of", "all", "squad", "member", "gamertags"] or null — include ALL members shown in the squad UI (including the local player). The local player is the center member.,
  "starting_loadout_value": the gear value number shown DIRECTLY ABOVE the loadout grid in the lobby/ready-up screen (has a gear/cog icon, e.g. "1.5K" = 1500, "3.2K" = 3200, "961" = 961). This is the total value of equipped gear going into the run. Convert K notation to full number. NOT the wallet balance from the top-left HUD bar. Or null if lobby screen not visible in video.,
  "player_level": runner level number visible in the lobby HUD bar (the FIRST number, next to the green circular icon, e.g. 33) or null,
  "vault_value": the VERY LAST number on the far RIGHT end of the top-left HUD bar (gear/cog icon ⚙, typically a large 5-digit number like 65131 or 82875). NOT the currency/box icon number which appears earlier. Or null,
  "survived": true if player extracted, false if died,
  "kills": total kills from STATS tab (Combatant Eliminations + Runner Eliminations). DO NOT estimate from gameplay — use the exact numbers from the STATS screen.,
  "combatant_eliminations": exact number from STATS tab "Combatant Eliminations" field,
  "runner_eliminations": exact number from STATS tab "Runner Eliminations" field,
  "deaths": 0 if EXFILTRATED, 1 if died,
  "crew_revives": exact number from STATS tab "Crew Revives" field,
  "duration_seconds": convert STATS tab "Run Time" (MM:SS format) to total seconds,
  "loot_value_total": exact number from STATS tab "Inventory Value" field. This is NEVER zero for a survived run. If STATS tab is not visible, check LOADOUT tab "Wallet Balance" gain amount.,
  "primary_weapon": name of primary weapon used,
  "secondary_weapon": name of secondary weapon used,
  "killed_by": gamertag of the player who landed the FINISHING blow (from death screen),
  "killed_by_weapon": weapon that killed you (if visible on death screen),
  "damage_contributors": [
    {"name": "gamertag", "damage": number, "finished": true/false}
  ] or null — ALL players/enemies who dealt damage to you on the death screen (the finisher has "finished": true, others contributed damage but didn't land the killing blow. e.g. [{"name": "Kestrel", "damage": 81, "finished": true}, {"name": "Osprey", "damage": 88, "finished": false}, {"name": "Bramble", "damage": 25, "finished": false}]),
  "spawn_coordinates": "two decimal numbers from the deployment loading screen (a BLACK or BLUE screen with yellow/green text showing map name and coordinates). The numbers are stacked vertically in small text BELOW the map description. Read EACH digit carefully — typically 6+ decimal digits like [522.803894, -39.408157]. DOUBLE-CHECK by re-examining the image before returning. Return null if unclear rather than guessing." or null,
  "spawn_location": "zone name visible on the in-game map or HUD if identifiable" or null,
  "grade": "YOUR rating of how well the player performed: S, A, B, C, D, or F (this is NOT from the game UI, YOU assign this grade based on the criteria below)",
  "highlights": [
    {
      "timestamp_seconds": number (seconds from start of video),
      "duration_seconds": 12,
      "type": "kill" or "death" or "loot" or "close_call" or "extraction" or "funny",
      "description": "Brief description of what happened"
    }
  ],
  "summary": "A narrative story of this run written in second person (you). Scale length to match the run: F/D grade or under 3 min = 1-2 sentences (quick death, not much to say); C grade or 3-5 min = 1 short paragraph; B grade or 5-10 min = 1-2 paragraphs; A/S grade or 10+ min = 2-4 paragraphs (full story treatment). Describe the flow like a sports commentator recap — the drop, key fights, turning points, and how it ended. Make it engaging and specific to what actually happened."
}

GRADING CRITERIA for "grade":
- S: Exceptional — survived with high kills (8+), big loot haul, clean execution
- A: Great run — survived, solid kills, good loot, few mistakes
- B: Solid — survived with decent stats, or died but put up a great fight
- C: Average — mediocre kills/loot, or died in an unremarkable way
- D: Poor — died quickly with little to show for it
- F: Disaster — died almost immediately, no kills, no loot

For highlights, identify the most exciting/notable moments:
- Player kills (especially PvP kills or multi-kills)
- Player death (the moment of dying)
- Close calls (nearly dying, clutch plays)
- Extraction moment
- Funny or unusual events
- Big loot finds

IMPORTANT: Do NOT leave numeric fields as 0 or null unless you are certain the data is not visible anywhere in the video. Check the post-match screens carefully — STATS tab, LOADOUT tab, and the top HUD bar all show inventory/loot values. A survived run with a "full bag" should ALWAYS have a non-zero loot_value_total.

Return ONLY valid JSON, no markdown fences, no explanation."""


# -- Helpers ----------------------------------------------------------------

def _find_claude_cli():
    """Find the claude CLI binary."""
    candidates = [
        shutil.which("claude"),
        os.path.expanduser("~/.local/bin/claude"),
        os.path.expanduser("~/.local/bin/claude.exe"),
        os.path.expanduser("~/AppData/Local/Programs/claude/claude.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _extract_json(text: str) -> dict:
    """Extract JSON from Sonnet response, handling extra text robustly."""
    text = text.strip()

    # Strip markdown fences
    if "```" in text:
        import re
        fence_match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
        if fence_match:
            text = fence_match.group(1).strip()

    # Find the first '{'
    start = text.find("{")
    if start == -1:
        # CLI sometimes outputs JSON mid-stream then commentary after.
        # Try finding JSON in reversed line order (last JSON block wins)
        lines = text.split("\n")
        for i in range(len(lines) - 1, -1, -1):
            if "{" in lines[i]:
                remainder = "\n".join(lines[i:])
                start = remainder.find("{")
                if start != -1:
                    text = remainder
                    start = text.find("{")
                    break
        if start == -1:
            raise ValueError(f"No JSON object found in response: {text[:200]}")

    candidate = text[start:]

    # First try: the whole thing from first { to end
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    # Second try: find balanced braces
    depth = 0
    for i, ch in enumerate(candidate):
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(candidate[:i + 1])
                except json.JSONDecodeError:
                    continue

    # Last resort: first { to last }
    end = text.rfind("}") + 1
    if end > start:
        try:
            return json.loads(text[start:end])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not extract valid JSON from response: {text[:500]}")


def _get_video_duration(video_path: str) -> float | None:
    """Get video duration in seconds using ffprobe."""
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration',
             '-of', 'csv=p=0', video_path],
            capture_output=True, text=True, timeout=10,
        )
        return float(probe.stdout.strip())
    except Exception:
        return None


# -- Frame extraction -------------------------------------------------------

def extract_key_frames(video_path: str, frames_dir: str, video_duration: float) -> str:
    """Extract key frames from start and end of video for Phase 1 analysis.

    Start window: first FRAME_DURATION_START seconds at FRAME_FPS_START -- deployment loading screen
    End window: last 30s at FRAME_FPS_END -- STATS, PROGRESS, LOADOUT tabs
    Resolution: FRAME_RESOLUTION px long edge (2K for legible UI text)
    """
    os.makedirs(frames_dir, exist_ok=True)

    # Start frames: first 60s at 0.5fps (~30 frames, just need the loading screen)
    # -ss BEFORE -i = fast input seeking (doesn't decode everything before the seek point)
    start_cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', '0',
        '-i', video_path,
        '-t', str(FRAME_DURATION_START),
        '-vf', f'scale={FRAME_RESOLUTION}:-2,fps={FRAME_FPS_START}',
        '-q:v', '3',
        os.path.join(frames_dir, 'start_%04d.jpg'),
    ]
    result = subprocess.run(start_cmd, capture_output=True, text=True, timeout=180)
    if result.returncode != 0:
        raise RuntimeError(f"Start frame extraction failed: {result.stderr[:200]}")

    # End frames: last 30s (higher fps — tabs flip fast)
    # -ss BEFORE -i for fast seeking into the 4K file
    end_start = max(0, video_duration - 30)
    end_cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', str(end_start),
        '-i', video_path,
        '-t', '30',
        '-vf', f'scale={FRAME_RESOLUTION}:-2,fps={FRAME_FPS_END}',
        '-q:v', '3',
        os.path.join(frames_dir, 'end_%04d.jpg'),
    ]
    result = subprocess.run(end_cmd, capture_output=True, text=True, timeout=180)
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

def _analyze_frames_with_api(frame_paths: list[str], prompt: str) -> dict:
    """Send frame images to Sonnet API as base64 image blocks."""
    import anthropic

    content = []
    for path in frame_paths:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
        })
    content.append({"type": "text", "text": prompt})

    print(f"[processor] Sending {len(frame_paths)} frames to Sonnet API...")
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    message = client.messages.create(
        model=_get_model_config()["api"],
        max_tokens=4096,
        messages=[{"role": "user", "content": content}],
    )
    return _extract_json(message.content[0].text)


def _analyze_frames_with_cli(frame_paths: list[str], prompt: str) -> dict:
    """Send frame images to Claude CLI for analysis (fallback when no API key)."""
    claude_bin = _find_claude_cli()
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
    cmd = [claude_bin, "-p", full_prompt, "--model", _get_model_config()["cli"],
           "--dangerously-skip-permissions", "--add-dir", frames_dir]

    print(f"[processor] Sending {len(frame_paths)} frames to CLI...")
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )

    output_lines = []
    try:
        for line in iter(proc.stdout.readline, b''):
            decoded = line.decode("utf-8", errors="replace").rstrip()
            if decoded:
                output_lines.append(decoded)
        proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("CLI timed out during Phase 1")

    output = "\n".join(output_lines).strip()
    if not output:
        raise RuntimeError("CLI returned no output for Phase 1")

    return _extract_json(output)


def _analyze_with_screenshots(deploy_jpg: str, readyup_jpg: str, frames_dir: str) -> dict:
    """New Phase 1: two focused CLI calls using screenshots + end frames.

    Call 1: deploy.jpg + readyup.jpg + readyup_loadout.jpg + shell references → map, coords, shell, loadout
    Call 2: end frames → stats, death, loot
    Merges results into one analysis dict.
    """
    from .config import _DATA_DIR
    claude_bin = _find_claude_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    analysis = {}

    # --- Call 1: Deployment + Loadout ---
    screenshots = []
    screenshot_dir = os.path.dirname(deploy_jpg)
    # Deploy screenshots — 3-shot burst (deploy_1/2/3) + legacy single (deploy.jpg)
    # Later shots are more likely to have the clear blue loading screen with coordinates
    for deploy_name in ['deploy_3', 'deploy_2', 'deploy_1', 'deploy']:
        full = os.path.join(screenshot_dir, f"{deploy_name}.jpg")
        crop = os.path.join(screenshot_dir, f"{deploy_name}_crop.jpg")
        if os.path.exists(crop):
            screenshots.append(os.path.abspath(crop).replace("\\", "/"))
        if os.path.exists(full):
            screenshots.append(os.path.abspath(full).replace("\\", "/"))
    # Add phase screenshots (new naming: readyup.jpg, run.jpg, deploying.jpg + crops)
    for phase in ['readyup', 'run', 'deploying']:
        full = os.path.join(screenshot_dir, f"{phase}.jpg")
        crop = os.path.join(screenshot_dir, f"{phase}_crop.jpg")
        if os.path.exists(full):
            screenshots.append(os.path.abspath(full).replace("\\", "/"))
        if os.path.exists(crop):
            screenshots.append(os.path.abspath(crop).replace("\\", "/"))
    # Legacy fallback: numbered readyup_1/2/3.jpg
    if not any(p in s for s in screenshots for p in ['readyup.jpg', 'run.jpg', 'deploying.jpg']):
        for i in range(1, 4):
            buf_path = os.path.join(screenshot_dir, f"readyup_{i}.jpg")
            if os.path.exists(buf_path):
                screenshots.append(os.path.abspath(buf_path).replace("\\", "/"))
    # Legacy fallback: single readyup.jpg
    if os.path.exists(readyup_jpg) and not any("readyup" in s for s in screenshots):
        screenshots.append(os.path.abspath(readyup_jpg).replace("\\", "/"))

    if screenshots:
        # Include shell reference images
        shell_refs = ""
        # Try to find shell images in multiple locations
        backend_dir = os.path.dirname(os.path.dirname(__file__))
        for shell_path_base in [
            os.path.join(backend_dir, "data", "images", "Shells"),  # bundled with backend
            os.path.join(backend_dir, "frontend", "src", "assets", "shells"),  # dev: frontend source
        ]:
            if os.path.isdir(shell_path_base):
                for f in sorted(os.listdir(shell_path_base)):
                    if f.endswith('.png'):
                        # Parse name: "assassin.png" -> "Assassin", "assassin-profile.png" -> "Assassin (profile)"
                        base = f.replace('.png', '')
                        if '-profile' in base:
                            display = base.replace('-profile', '').capitalize() + ' (profile view)'
                        else:
                            display = base.capitalize() + ' (action pose)'
                        shell_refs += f"\n- {display}: {os.path.abspath(os.path.join(shell_path_base, f)).replace(chr(92), '/')}"
                break

        image_list = "\n".join(f"- {p}" for p in screenshots)
        prompt1 = f"""Read these Marathon (2026 extraction shooter) screenshots. You may receive multiple images:
1. **deploy_1/2/3.jpg** + **deploy_1/2/3_crop.jpg** — 3 burst shots of the deployment loading screen taken 500ms apart. The LATER shots (deploy_3, deploy_2) are more likely to show the actual blue loading screen with clear map name and spawn coordinates. The EARLIER shot (deploy_1) may catch the contract/lobby screen before the loading screen appears. **ALWAYS prefer _crop.jpg versions** — they are center-cropped and much easier to read. Use the CLEAREST image with visible coordinates. Legacy single deploy.jpg may also be present as fallback.
2. **readyup.jpg** (READY UP screen), **run.jpg** (RUN screen), **deploying.jpg** (DEPLOYING screen) — one screenshot from each pre-deployment phase. Each may also have a **_crop.jpg** version (center-cropped to focus on loadout/shell/HUD). **ALWAYS examine _crop.jpg versions FIRST** — they are higher detail for the important center content. Fall back to full screenshots only if crops are missing or unclear. Some may be black/loading screens — IGNORE those and use the ones with actual game content (shell visible, loadout grid, weapons, map name, crew size, gamertag).

**CRITICAL: These screenshots may span multiple lobbies** (player swapped lobbies or joined a friend). The screenshots have different file timestamps — **ALWAYS prefer the MOST RECENT screenshot** (by file modification time) for loadout, shell, weapons, squad, and map data. An older screenshot may show a previous lobby with a different kit, map, or squad. When data conflicts between screenshots (different map names, different loadouts, different squad), **trust the newest one**. The chronological order is: readyup (earliest) → run (middle) → deploying (latest/closest to deployment).

{image_list}
{f'{chr(10)}Shell reference images — use these to identify the shell:{shell_refs}' if shell_refs else ''}

**SHELL IDENTIFICATION:**
The six shells are: Assassin, Destroyer, Recon, Thief, Triage, Vandal.
Players equip cosmetic skins that completely change the helmet, armor, and colors.
Do NOT rely on armor, helmet, or color to identify the shell.
Instead, match by FACIAL GEOMETRY: face shape, eye shape, nose, mouth, and facial structure. These never change across skins.
Compare the face in the ready-up screenshot to the reference images.

Key distinguishing features:
- **Assassin**: hooded, narrow face, glowing red/orange eyes, pale skin, angular features
- **Destroyer**: bulky build, full helmet with visor (face often hidden), stocky frame
- **Recon**: full helmet with large visor/goggles, robotic appearance, face not visible
- **Thief**: East Asian female face, dark hair in bun/topknot, facial tattoos/markings on cheek, lipstick
- **Triage**: masculine face, split-tone skin (light/dark), green eyes, headphones/ear pieces, cross/plus markings
- **Vandal**: feminine face, wider/rounder face than Thief, fuller lips, often has horns or spiked hair in skins, nose piercing

**FULL SCREEN INFO (from readyup.jpg / run.jpg / deploying.jpg FULL screenshots, NOT crops):**
- Map name (e.g. PERIMETER) and crew size (e.g. "Crew: Solo", "Crew: Duo")
- **Ranked mode**: Check if the word "Ranked" appears ABOVE the map name (e.g. "Ranked" above "PERIMETER"). This indicates a ranked match with a $3,000 loadout requirement. If "Ranked" is visible, set is_ranked to true.
- Player gamertag (shown above the LOCAL player's character, CENTER of screen)
- Squad members: ALL gamertags visible above each character (local player is CENTER, squad mates are LEFT and RIGHT). Include ALL members including the local player.
**LOADOUT VALUE (from _crop.jpg screenshots):**
- The gear icon number shown DIRECTLY ABOVE the loadout grid (e.g. "1.5K" = 1500, "830", "3.3K" = 3300). Convert K notation to full number.

Extract and return ONLY valid JSON:
{{
  "map_name": "Perimeter" or "Outpost" or "Dire Marsh" or "Cryo Archive" or null,
  "spawn_coordinates": [x, y] from the deployment loading screen (a BLACK or BLUE screen showing the map name, description, and coordinates in yellow/green text). The coordinates are TWO decimal numbers stacked vertically in small text BELOW the map description (below "AGRICULTURAL AND HARVESTING OPERATIONS" etc.). Read EACH digit carefully — these are typically 6+ decimal digits like 522.803894 and -39.408157. DOUBLE-CHECK your reading: re-examine the image and verify every digit before returning. If you cannot read them clearly, return null rather than guessing. Format: [first_number, second_number] or null,
  "shell_name": "Assassin" or "Destroyer" or "Recon" or "Thief" or "Triage" or "Vandal" or null,
  "player_gamertag": "gamertag of LOCAL player (CENTER character)" or null,
  "squad_members": ["all", "gamertags", "visible above each character"] or null — include ALL members (local player is center, mates are left/right),
  "crew_size": "Solo" or "Duo" or "Trio" or null,
  "loadout_value": total loadout value as integer (from gear icon above loadout grid, convert K notation) or null,
  "is_ranked": true if "Ranked" text appears above the map name, false otherwise,
}}

Use null for anything not visible."""

        deploy_dir = os.path.dirname(deploy_jpg) if os.path.exists(deploy_jpg) else "."
        cmd1 = [claude_bin, "-p", prompt1, "--model", _get_model_config()["cli"], "--thinking", "enabled",
                "--dangerously-skip-permissions", "--add-dir", deploy_dir]

        print(f"[processor] CLI Call 1: {len(screenshots)} screenshots...")
        proc = subprocess.Popen(cmd1, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        output1 = []
        try:
            for line in iter(proc.stdout.readline, b''):
                decoded = line.decode("utf-8", errors="replace").rstrip()
                if decoded:
                    output1.append(decoded)
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            print("[processor] CLI Call 1 timed out")

        text1 = "\n".join(output1).strip()
        if text1:
            try:
                deploy_data = _extract_json(text1)
                analysis.update(deploy_data)
                print(f"[processor] Call 1: map={deploy_data.get('map_name')} shell={deploy_data.get('shell_name')}")
            except Exception as e:
                print(f"[processor] Call 1 parse failed: {e}")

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
        all_images = endgame_screenshots + all_end_frames
        print(f"[processor] {len(endgame_screenshots)} endgame screenshots + {len(all_end_frames)} end frames")

        # Save copies of end frames to screenshots folder for debugging
        import shutil
        screenshots_dir = os.path.dirname(deploy_jpg) if os.path.exists(deploy_jpg) else None
        if screenshots_dir:
            endframes_dir = os.path.join(screenshots_dir, "endframes")
            os.makedirs(endframes_dir, exist_ok=True)
            for frame_path in all_end_frames:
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
            cmd2 = [claude_bin, "-p", prompt2, "--model", _get_model_config()["cli"],
                    "--dangerously-skip-permissions", "--add-dir", frames_parent]

            print(f"[processor] CLI Call 2 batch {batch_idx + 1}/{len(batches)}: {len(batch)} frames...")
            proc2 = subprocess.Popen(cmd2, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            output2 = []
            try:
                for line in iter(proc2.stdout.readline, b''):
                    decoded = line.decode("utf-8", errors="replace").rstrip()
                    if decoded:
                        output2.append(decoded)
                proc2.wait(timeout=600)
            except subprocess.TimeoutExpired:
                proc2.kill()
                print(f"[processor] CLI Call 2 batch {batch_idx + 1} timed out")
                continue

            text2 = "\n".join(output2).strip()
            if text2:
                try:
                    stats_data = _extract_json(text2)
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
    """Analyze extracted frames for Phase 1 stats (FALLBACK — old pipeline).

    Uses API (preferred for speed) with CLI fallback.
    """
    frame_paths = _get_frame_paths(frames_dir)
    if not frame_paths:
        raise RuntimeError("No frames found in frames directory")

    print(f"[processor] Phase 1: {len(frame_paths)} total frames extracted")

    # API can handle many images — send all
    if settings.anthropic_api_key:
        try:
            return _analyze_frames_with_api(frame_paths, PHASE1_CALL2_PROMPT)
        except Exception as e:
            print(f"[processor] Phase 1 API failed: {e}")
            claude_bin = _find_claude_cli()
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

    claude_bin = _find_claude_cli()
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
    for f in glob_mod.glob(os.path.join(frames_dir, 'end_*.jpg')):
        os.remove(f)
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', str(start_sec), '-t', str(duration),
        '-i', video_path,
        '-vf', f'scale={FRAME_RESOLUTION}:-2,fps={fps}',
        '-q:v', '3',
        os.path.join(frames_dir, 'end_%04d.jpg'),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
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

        for f in glob_mod.glob(os.path.join(frames_dir, 'start_*.jpg')):
            os.remove(f)
        cmd = [
            'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
            '-ss', str(search_offset), '-t', str(chunk_duration),
            '-i', video_path,
            '-vf', f'scale={FRAME_RESOLUTION}:-2,fps={FRAME_FPS_START}',
            '-q:v', '3',
            os.path.join(frames_dir, 'start_%04d.jpg'),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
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


# No compression needed — Rust recorder produces proper H.264 MP4 at native resolution


def compress_for_api(input_path: str, output_path: str, max_size_mb: int = 20) -> bool:
    """Compress video to 720p low-bitrate for API upload."""
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-i', input_path,
        '-vf', 'scale=1280:720',
        '-r', '2',
        '-c:v', 'libx264', '-crf', '32', '-preset', 'fast',
        '-an',
        output_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            print(f"[processor] Compression failed: {result.stderr}")
            return False

        size_mb = os.path.getsize(output_path) / (1024 * 1024)
        print(f"[processor] Compressed: {size_mb:.1f}MB")

        if size_mb > max_size_mb:
            cmd2 = [
                'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
                '-i', input_path,
                '-vf', 'scale=854:480',
                '-r', '1',
                '-c:v', 'libx264', '-crf', '38', '-preset', 'fast',
                '-an',
                output_path,
            ]
            result2 = subprocess.run(cmd2, capture_output=True, text=True, timeout=120)
            if result2.returncode != 0:
                print(f"[processor] Re-compression failed: {result2.stderr[:200]}")
                return False
            size_mb = os.path.getsize(output_path) / (1024 * 1024)
            print(f"[processor] Re-compressed: {size_mb:.1f}MB")

        return True
    except Exception as e:
        print(f"[processor] Compression error: {e}")
        return False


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
            except Exception:
                pass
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


def _analyze_phase2_with_cli(video_path: str, run_id: int | None = None) -> dict:
    """Send video to CLI for Phase 2 narrative analysis."""
    claude_bin = _find_claude_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    abs_path = os.path.abspath(video_path).replace("\\", "/")
    phase1_context = _get_phase1_context(run_id)
    prompt = f"""There is a gameplay video file at: {abs_path}

Use ffmpeg to extract frames from the video, then read them to analyze the gameplay. Steps:
1. Use ffprobe to get the video duration
2. Extract frames at 1fps using ffmpeg with burned-in timestamps. Use this exact command:
   ffmpeg -i VIDEO -vf "fps=1,drawtext=text='%{{pts\\:hms}}':x=10:y=10:fontsize=36:fontcolor=white:box=1:boxcolor=black@0.5:boxborderw=5" -q:v 3 OUTPUT_DIR/frame_%04d.jpg
   This overlays MM:SS timestamps on each frame so you can read exact times directly from the images.
3. Read the extracted frames — the timestamp is BURNED INTO each frame in the top-left corner. Use THESE visible timestamps for your highlight timestamps, not frame index math.
4. After analyzing ALL frames, output the JSON result

ABSOLUTE REQUIREMENT: After you have completed your analysis, your VERY LAST message must contain the JSON object. Do NOT say "the JSON was output above" or "see my previous response" — you MUST output the complete JSON again as your final output. Even if you already output it earlier, REPEAT IT as your last message. The JSON must start with {{ and end with }}.

{phase1_context}

{PHASE2_PROMPT}"""

    video_dir = os.path.dirname(abs_path)
    cmd = [claude_bin, "-p", prompt, "--model", _get_model_config()["cli"],
           "--dangerously-skip-permissions", "--add-dir", video_dir]
    print(f"[processor-p2] CLI analyzing video for narrative...")

    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )

    output_lines = []
    try:
        for line in iter(proc.stdout.readline, b''):
            decoded = line.decode("utf-8", errors="replace").rstrip()
            if decoded:
                output_lines.append(decoded)
                preview = decoded[:200] if len(decoded) > 200 else decoded
                print(f"[cli-p2] {preview}".encode('ascii', errors='replace').decode())
        proc.wait(timeout=1800)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("Phase 2 CLI timed out after 30 minutes")

    stderr_out = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
    if stderr_out:
        print(f"[cli-p2 stderr] {stderr_out[:500]}")

    output = "\n".join(output_lines).strip()
    if not output:
        raise RuntimeError(f"Phase 2 CLI returned no output. exit={proc.returncode}")

    return _extract_json(output)


def _analyze_phase2_with_api(video_path: str, run_id: int | None = None) -> dict:
    """Send video to API for Phase 2 narrative analysis (fallback)."""
    import anthropic

    with open(video_path, "rb") as f:
        video_data = base64.standard_b64encode(f.read()).decode("utf-8")

    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    print(f"[processor-p2] Sending {size_mb:.1f}MB video to API for narrative...")

    phase1_context = _get_phase1_context(run_id)
    prompt_text = f"{phase1_context}\n\n{PHASE2_PROMPT}" if phase1_context else PHASE2_PROMPT

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    message = client.messages.create(
        model=_get_model_config()["api"],
        max_tokens=4096,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "video",
                    "source": {
                        "type": "base64",
                        "media_type": "video/mp4",
                        "data": video_data,
                    },
                },
                {"type": "text", "text": prompt_text},
            ],
        }],
    )
    return _extract_json(message.content[0].text)


def analyze_video_phase2(video_path: str, run_id: int | None = None) -> dict:
    """Phase 2: analyze video for narrative content. CLI first, API fallback."""
    claude_bin = _find_claude_cli()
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
        return _analyze_phase2_with_api(video_path, run_id=run_id)

    raise RuntimeError("No Claude auth available for Phase 2")


# -- Legacy video analysis (fallback for Phase 1 failure) ------------------

def analyze_with_api(video_path: str) -> dict:
    """Send video to Claude Sonnet via API key."""
    import anthropic

    with open(video_path, "rb") as f:
        video_data = base64.standard_b64encode(f.read()).decode("utf-8")

    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    print(f"[processor] Sending {size_mb:.1f}MB video to Sonnet API...")

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    message = client.messages.create(
        model=_get_model_config()["api"],
        max_tokens=4096,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "video",
                    "source": {
                        "type": "base64",
                        "media_type": "video/mp4",
                        "data": video_data,
                    },
                },
                {"type": "text", "text": VIDEO_PROMPT},
            ],
        }],
    )
    return _extract_json(message.content[0].text)


def analyze_with_cli(video_path: str) -> dict:
    """Send video to Claude Sonnet via CLI (uses OAuth/Max subscription)."""
    claude_bin = _find_claude_cli()
    if not claude_bin:
        raise RuntimeError("Claude CLI not found")

    abs_path = os.path.abspath(video_path).replace("\\", "/")
    prompt = f"""There is a gameplay video file at: {abs_path}

Analyze this video and extract the information below. You have access to ffmpeg and ffprobe to inspect the video, extract frames, and read them.

{VIDEO_PROMPT}"""

    cmd = [claude_bin, "-p", prompt, "--model", _get_model_config()["cli"],
           "--dangerously-skip-permissions"]
    print(f"[processor] CLI command: {' '.join(cmd[:5])}...")
    print(f"[processor] Video path: {abs_path}")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    output_lines = []
    try:
        for line in iter(proc.stdout.readline, b''):
            decoded = line.decode("utf-8", errors="replace").rstrip()
            if decoded:
                output_lines.append(decoded)
                preview = decoded[:200] if len(decoded) > 200 else decoded
                print(f"[cli] {preview}".encode('ascii', errors='replace').decode())

        proc.wait(timeout=1800)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("CLI timed out after 30 minutes")

    stderr_out = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
    if stderr_out:
        print(f"[cli stderr] {stderr_out[:500]}")

    output = "\n".join(output_lines).strip()
    print(f"[processor] CLI finished: exit={proc.returncode}, output={len(output)} chars")

    if not output:
        raise RuntimeError(f"CLI returned no output. exit={proc.returncode}, stderr: {stderr_out[:500]}")

    return _extract_json(output)


def analyze_video(video_path: str) -> dict:
    """Legacy: analyze video using CLI first, fallback to API."""
    claude_bin = _find_claude_cli()
    if claude_bin:
        try:
            return analyze_with_cli(video_path)
        except Exception as e:
            print(f"[processor] CLI failed: {e}")
            if settings.anthropic_api_key:
                print("[processor] Falling back to API...")
            else:
                raise

    if settings.anthropic_api_key:
        return analyze_with_api(video_path)

    raise RuntimeError("No Claude auth available. Install Claude CLI or set ANTHROPIC_API_KEY.")


# -- Clip cutting -----------------------------------------------------------

def _generate_sprite_sheet(video_path: str, duration: float):
    """Generate a sprite sheet (thumbnail grid) for hover scrub preview."""
    import math
    sprite_path = video_path.replace(".mp4", "_sprite.jpg")
    try:
        # Frame count: 3 frames per second of clip, minimum 30, cap at 300
        total_frames = min(300, max(30, int(duration * 3)))
        fps = total_frames / max(1, duration)
        cols = min(10, total_frames)
        rows = math.ceil(total_frames / cols)

        # Timeout scales with duration: at least 30s, up to 10min for long recordings
        timeout = max(30, min(600, int(duration * 1.2)))

        result = subprocess.run(
            ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
             '-i', video_path,
             '-vf', f'fps={fps},scale=384:-1,tile={cols}x{rows}',
             '-q:v', '5', '-frames:v', '1',
             sprite_path],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode == 0 and os.path.exists(sprite_path):
            size_kb = os.path.getsize(sprite_path) / 1024
            print(f"[processor] Sprite sheet: {os.path.basename(sprite_path)} ({total_frames} frames, {cols}x{rows}, {size_kb:.0f}KB)")
        else:
            print(f"[processor] Sprite generation failed: {result.stderr[:200]}")
    except Exception as e:
        print(f"[processor] Sprite error: {e}")


def cut_clips(source_path: str, clips_dir: str, highlights: list[dict], run_timestamp: str | None = None) -> list[str]:
    """Cut highlight clips from the original recording using stream copy.

    No re-encoding — instant cuts from the H.264 source at native resolution (4K).
    Uses the run's recording timestamp in filename to link clips to runs.
    Returns list of clip file paths.
    """
    tag = run_timestamp or datetime.now().strftime('%Y%m%d_%H%M%S')

    # Each run gets its own subfolder
    run_clips_dir = os.path.join(clips_dir, f"run_{tag}")
    os.makedirs(run_clips_dir, exist_ok=True)
    clip_paths = []

    for i, h in enumerate(highlights):
        ts = h.get("timestamp_seconds", 0)
        dur = min(h.get("duration_seconds", 12), 25)  # Hard cap at 25s
        clip_type = h.get("type", "highlight")

        # Encounter clips (pvp_kill, death, close_call, combat) timestamp the encounter start
        # — no lead-up needed. Moment clips (extraction, loot, funny) get 3s lead-up.
        encounter_types = {"pvp_kill", "death", "revive", "close_call", "combat"}
        lead_up = 0 if clip_type in encounter_types else 3
        start = max(0, ts - lead_up)

        filename = f"clip_{tag}_{clip_type}_{i+1}.mp4"
        clip_path = os.path.join(run_clips_dir, filename)

        # Stream copy — no re-encoding, instant cuts at native resolution.
        # Source is already proper H.264 MP4 from Rust recorder.
        cmd = [
            'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
            '-ss', str(start),
            '-i', source_path,
            '-t', str(dur),
            '-c:v', 'copy',
            '-an',
            '-movflags', '+faststart',
            clip_path,
        ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                print(f"[processor] Clip encode failed: {result.stderr[:200]}")
                continue
            if os.path.exists(clip_path) and os.path.getsize(clip_path) > 0:
                size_mb = os.path.getsize(clip_path) / (1024 * 1024)
                clip_paths.append(clip_path)
                print(f"[processor] Clip saved: {filename} ({clip_type} @ {ts}s, {size_mb:.1f}MB)")

                # Generate thumbnail at the action point (3s into clip = where the tagged moment is)
                thumb_path = clip_path.replace(".mp4", "_thumb.jpg")
                try:
                    subprocess.run(
                        ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
                         '-ss', str(min(4, dur - 1)), '-i', clip_path,
                         '-vframes', '1', '-vf', 'scale=384:-1',
                         '-q:v', '5', thumb_path],
                        capture_output=True, timeout=10,
                    )
                except Exception:
                    pass

                # Generate sprite sheet for hover scrub
                _generate_sprite_sheet(clip_path, dur)
            else:
                print(f"[processor] Clip failed (empty): {filename}")
        except Exception as e:
            print(f"[processor] Clip error: {e}")

    return clip_paths


# -- Database operations ----------------------------------------------------

def _get_finisher_damage(analysis: dict) -> int | None:
    """Extract the finisher's damage from damage_contributors or killed_by_damage."""
    contributors = analysis.get("damage_contributors")
    if contributors and isinstance(contributors, list):
        for c in contributors:
            if c.get("finished"):
                return c.get("damage")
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


def save_run_to_db(analysis: dict, run_date: datetime | None = None) -> int | None:
    """Insert the analyzed run into the database. Returns the run ID.

    Also creates a spawn point if coordinates were extracted from the
    deployment loading screen, and matches the shell (runner) by name.
    """
    from .database import SessionLocal
    from .models import Run, SpawnPoint, Runner

    try:
        db = SessionLocal()

        # Create or match spawn point from loading screen coordinates.
        COORD_THRESHOLD = 10.0
        spawn_point_id = None
        coords = analysis.get("spawn_coordinates")
        if coords and isinstance(coords, list) and len(coords) == 2:
            coord_x, coord_y = float(coords[0]), float(coords[1])

            all_spawns = db.query(SpawnPoint).filter(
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
                spawn_point_id = best_match.id
                n = len(best_match.runs) + 1
                best_match.game_coord_x = best_match.game_coord_x + (coord_x - best_match.game_coord_x) / n
                best_match.game_coord_y = best_match.game_coord_y + (coord_y - best_match.game_coord_y) / n
                db.commit()
                print(f"[processor] Matched spawn #{spawn_point_id} '{best_match.spawn_location}' (dist={best_dist:.1f}, avg updated)")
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
                    map_name=analysis.get("map_name") or "Unknown",
                    spawn_location=spawn_name,
                    game_coord_x=coord_x,
                    game_coord_y=coord_y,
                    x=staging_x,
                    y=staging_y,
                )
                db.add(spawn)
                db.commit()
                db.refresh(spawn)
                spawn_point_id = spawn.id
                print(f"[processor] New spawn #{spawn_point_id} {spawn_name} at staging ({staging_x}, {staging_y})")

        # Match shell (runner) by name from lobby screen
        runner_id = None
        shell_name = analysis.get("shell_name")
        if shell_name:
            runner = db.query(Runner).filter(
                Runner.name.ilike(shell_name)
            ).first()
            if runner:
                runner_id = runner.id
                print(f"[processor] Matched shell: {runner.name} (#{runner.id})")
            else:
                runner = Runner(name=shell_name)
                db.add(runner)
                db.commit()
                db.refresh(runner)
                runner_id = runner.id
                print(f"[processor] New shell created: {shell_name} (#{runner.id})")

        # Use session from analysis (injected from .session marker) or create new
        _sid = analysis.get("_session_id")
        if not _sid:
            try:
                from .main import get_or_create_session
                _sid = get_or_create_session()
            except ImportError:
                _sid = None

        run = Run(
            map_name=analysis.get("map_name"),
            date=run_date or datetime.utcnow(),
            session_id=_sid,
            survived=analysis.get("survived"),
            kills=analysis.get("kills", 0),
            combatant_eliminations=analysis.get("combatant_eliminations", 0),
            runner_eliminations=analysis.get("runner_eliminations", 0),
            deaths=analysis.get("deaths", 0),
            assists=analysis.get("assists", 0),
            crew_revives=analysis.get("crew_revives", 0),
            duration_seconds=analysis.get("duration_seconds"),
            loot_value_total=analysis.get("loot_value_total", 0.0),
            primary_weapon=analysis.get("primary_weapon"),
            secondary_weapon=analysis.get("secondary_weapon"),
            killed_by=analysis.get("killed_by"),
            killed_by_damage=_get_finisher_damage(analysis),
            killed_by_weapon=analysis.get("killed_by_weapon"),
            damage_contributors=analysis.get("damage_contributors"),
            starting_loadout_value=analysis.get("starting_loadout_value") or analysis.get("loadout_value"),
            player_level=analysis.get("player_level"),
            vault_value=analysis.get("vault_value"),
            player_gamertag=analysis.get("player_gamertag"),
            squad_members=analysis.get("squad_members"),
            spawn_point_id=spawn_point_id,
            runner_id=runner_id,
            grade=analysis.get("grade"),
            summary=analysis.get("summary"),
            notes=_build_notes(analysis),
            is_ranked=analysis.get("is_ranked", False),
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id
        db.close()
        print(f"[processor] Run #{run_id} saved to database")
        return run_id
    except Exception as e:
        print(f"[processor] DB error: {e}")
        db.close()
        return None


def update_run_phase2(run_id: int, phase2_data: dict) -> bool:
    """Update an existing run with Phase 2 narrative data.

    Only writes grade, summary -- NEVER overwrites Phase 1 stats.
    """
    from .database import SessionLocal
    from .models import Run

    try:
        db = SessionLocal()
        run = db.query(Run).filter(Run.id == run_id).first()
        if not run:
            print(f"[processor-p2] Run #{run_id} not found for Phase 2 update")
            db.close()
            return False

        if phase2_data.get("grade"):
            run.grade = phase2_data["grade"]
        if phase2_data.get("summary"):
            run.summary = phase2_data["summary"]

        db.commit()
        db.close()
        print(f"[processor-p2] Run #{run_id} updated with Phase 2 (grade={phase2_data.get('grade')})")
        return True
    except Exception as e:
        print(f"[processor-p2] DB update error: {e}")
        db.close()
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

def process_recording(recording_path: str, clips_dir: str, on_phase=None) -> dict:
    """Phase 1 pipeline: extract frames -> analyze stats -> save to DB.

    Returns a result dict with status, run_id, and phase1_only flag.
    If Phase 1 fails, falls back to legacy full-video analysis.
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
        "phase1_only": False,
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
        "started_at": datetime.utcnow().isoformat(),
    }

    # Get video duration
    video_duration = _get_video_duration(recording_path)
    if video_duration:
        metrics["video_duration_seconds"] = round(video_duration, 1)

    # Get resolution
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'stream=width,height',
             '-of', 'csv=p=0', recording_path],
            capture_output=True, text=True, timeout=10,
        )
        wh = probe.stdout.strip().split(',')
        if len(wh) >= 2:
            metrics["resolution"] = f"{wh[0]}x{wh[1]}"
    except Exception:
        pass

    # Extract run timestamp from recording filename
    rec_basename = os.path.basename(recording_path).replace(".mp4", "").replace("run_", "")
    try:
        run_date = datetime.strptime(rec_basename, "%Y%m%d_%H%M%S")
    except ValueError:
        run_date = None

    analysis = None
    use_legacy = False

    # -- Check for OCR screenshots (new pipeline) -------------------------
    rec_name = os.path.basename(recording_path).replace(".mp4", "")
    from .config import _DATA_DIR
    run_screenshots = os.path.join(_DATA_DIR, "clips", rec_name, "screenshots")
    deploy_jpg = os.path.join(run_screenshots, "deploy.jpg")
    readyup_jpg = os.path.join(run_screenshots, "readyup.jpg")
    endgame_marker = recording_path + ".endgame"

    has_readyup = os.path.exists(readyup_jpg) or any(
        os.path.exists(os.path.join(run_screenshots, f"readyup_{i}.jpg")) for i in range(1, 4)
    )
    has_deploy = os.path.exists(deploy_jpg) or any(
        os.path.exists(os.path.join(run_screenshots, f"deploy_{i}.jpg")) for i in range(1, 4)
    )
    has_screenshots = has_deploy or has_readyup

    # Read run metadata (ranked flag, etc.)
    _run_metadata = {}
    _metadata_path = os.path.join(run_screenshots, "metadata.json")
    if os.path.exists(_metadata_path):
        try:
            import json as _json
            _run_metadata = _json.load(open(_metadata_path))
            print(f"[processor] Run metadata: {_run_metadata}")
        except Exception:
            pass

    # Read endgame timestamp if available
    endgame_ts = None
    if os.path.exists(endgame_marker):
        try:
            endgame_ts = float(open(endgame_marker).read().strip())
            print(f"[processor] Endgame timestamp: {endgame_ts:.1f}s")
        except Exception:
            pass

    # -- Try Phase 1: screenshot-based or frame extraction -----------------
    if video_duration:
        frames_dir = recording_path.replace(".mp4", "_frames")
        try:
            phase("extracting_frames")
            t0 = time.time()

            if has_screenshots:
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
                    subprocess.run(end_cmd, capture_output=True, text=True, timeout=180)
                metrics["frame_extraction_seconds"] = round(time.time() - t0, 1)
            else:
                # FALLBACK: full frame extraction (no screenshots available)
                print("[processor] No screenshots — using full frame extraction")
                extract_key_frames(recording_path, frames_dir, video_duration)
                metrics["frame_extraction_seconds"] = round(time.time() - t0, 1)

            phase("analyzing_stats")
            t0 = time.time()

            if has_screenshots:
                # NEW: Two-call analysis with screenshots
                analysis = _analyze_with_screenshots(
                    deploy_jpg, readyup_jpg, frames_dir
                )
            else:
                # FALLBACK: old frame-based analysis
                analysis = analyze_frames_phase1(frames_dir)

            # Retry with expanded windows if key screens not found (fallback only)
            if not has_screenshots:
                analysis = _maybe_expand_and_retry(
                    analysis, recording_path, frames_dir, video_duration
                )

            metrics["phase1_analysis_seconds"] = round(time.time() - t0, 1)
            result["phase1_only"] = True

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
            except Exception:
                pass

            phase("phase1_failed", detail=error_detail)
            import time as _time
            _time.sleep(3)
            use_legacy = True
        finally:
            if os.path.isdir(frames_dir):
                shutil.rmtree(frames_dir, ignore_errors=True)
    else:
        print("[processor] Could not determine video duration, using legacy pipeline")
        phase("phase1_failed", detail="Could not read video duration")
        import time as _time
        _time.sleep(2)
        use_legacy = True

    # -- Legacy fallback: full video analysis (no screenshots available) ---
    if use_legacy:
        analysis_path = recording_path
        compressed_path = None
        t0 = time.time()

        phase("analyzing")
        try:
            analysis = analyze_video(analysis_path)
            metrics["analysis_seconds"] = round(time.time() - t0, 1)
        except Exception as e:
            print(f"[processor] Legacy analysis failed: {e}")
            metrics["status"] = "error"
            metrics["error"] = str(e)[:200]
            _save_metrics(metrics)
            if compressed_path and os.path.exists(compressed_path):
                os.remove(compressed_path)
            return result

        if compressed_path and os.path.exists(compressed_path):
            os.remove(compressed_path)

        result["phase1_only"] = False  # Legacy has everything

    if not analysis:
        return result

    result["analysis"] = analysis

    # Merge run metadata (ranked flag, etc.) into analysis
    if _run_metadata:
        if _run_metadata.get("is_ranked") and not analysis.get("is_ranked"):
            analysis["is_ranked"] = True

    # Inject session ID from .session marker into analysis for save_run_to_db
    _session_marker = recording_path + ".session"
    if os.path.exists(_session_marker):
        try:
            analysis["_session_id"] = int(open(_session_marker).read().strip())
        except Exception:
            pass

    # -- Save to database --------------------------------------------------
    phase("saving")
    run_id = save_run_to_db(analysis, run_date=run_date)
    result["run_id"] = run_id

    # If legacy (not phase1_only), also cut clips now since we have highlights
    if not result["phase1_only"]:
        phase("cutting_clips")
        highlights = analysis.get("highlights", [])
        if highlights:
            result["clips"] = cut_clips(
                recording_path, clips_dir, highlights, run_timestamp=rec_basename
            )
            print(f"[processor] Created {len(result['clips'])} clips")

    # Metrics
    metrics["total_seconds"] = round(time.time() - pipeline_start, 1)
    metrics["status"] = "phase1_done" if result["phase1_only"] else "success"
    metrics["run_id"] = run_id
    metrics["clips_count"] = len(result.get("clips", []))
    metrics["map"] = analysis.get("map_name")
    metrics["grade"] = analysis.get("grade")
    _save_metrics(metrics)

    result["status"] = "success"
    return result


def process_recording_phase2(
    recording_path: str, clips_dir: str, run_id: int, on_phase=None
) -> dict:
    """Phase 2 pipeline: narrative analysis -> update run -> cut clips.

    Sends full video to Claude for narrative analysis, grade, and highlight
    timestamps. Clips are cut using stream copy (no re-encoding).
    Runs after Phase 1 completes. If it fails, the run keeps Phase 1 data.
    """
    def phase(name, detail=None):
        if on_phase:
            on_phase(name, detail=detail)

    result = {
        "status": "error",
        "clips": [],
    }

    rec_basename = os.path.basename(recording_path).replace(".mp4", "").replace("run_", "")
    pipeline_start = time.time()

    # Recording is native resolution from Rust recorder — send full video to Claude
    analysis_path = recording_path
    compressed_path = None

    # Step 2: Analyze video for narrative
    phase("analyzing_gameplay")
    t0 = time.time()
    try:
        phase2_data = analyze_video_phase2(analysis_path, run_id=run_id)
        print(f"[processor-p2] Phase 2 analysis took {time.time() - t0:.0f}s, "
              f"grade={phase2_data.get('grade')}")
    except Exception as e:
        import traceback
        print(f"[processor-p2] Phase 2 analysis failed: {e}")
        print(f"[processor-p2] Traceback:\n{traceback.format_exc()}")
        # Log to file
        try:
            log_path = os.path.join(os.path.dirname(recording_path), "phase2_errors.log")
            with open(log_path, "a") as f:
                from datetime import datetime as _dt
                f.write(f"\n--- {_dt.now().isoformat()} | run #{run_id} | {os.path.basename(recording_path)} ---\n")
                f.write(traceback.format_exc())
                f.write("\n")
        except Exception:
            pass
        if compressed_path and os.path.exists(compressed_path):
            os.remove(compressed_path)
        result["status"] = "phase2_failed"
        return result

    # Clean up compressed file
    if compressed_path and os.path.exists(compressed_path):
        os.remove(compressed_path)

    # Step 3: Update run with narrative data (never overwrites stats)
    update_run_phase2(run_id, phase2_data)

    # Step 4: Cut clips from original 4K
    phase("cutting_clips")
    highlights = phase2_data.get("highlights", [])
    if highlights:
        result["clips"] = cut_clips(
            recording_path, clips_dir, highlights, run_timestamp=rec_basename
        )
        print(f"[processor-p2] Created {len(result['clips'])} clips")

    # Re-mark as unviewed AFTER everything is done (grade, summary, clips all ready)
    try:
        from .database import SessionLocal
        from .models import Run
        db = SessionLocal()
        run = db.query(Run).filter(Run.id == run_id).first()
        if run:
            run.viewed = False
            db.commit()
        db.close()
    except Exception:
        pass

    result["status"] = "success"
    print(f"[processor-p2] Phase 2 complete in {time.time() - pipeline_start:.0f}s")
    return result
