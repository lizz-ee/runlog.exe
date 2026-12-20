# runlog.exe

A local-first desktop companion for **Marathon** (Bungie, 2026). Play your runs, stats appear automatically.

Captures run screenshots or records gameplay with a GPU capture engine, then extracts stats, grades performance, writes run reports, generates highlight clips, and powers a tactical advisor. Uncertain readings retain their evidence for review and correction. The default local processor works offline.

---

## How It Works

```
1. Launch runlog.exe — sits in your system tray
2. Launch Marathon — detected automatically via Windows Graphics Capture
3. Play normally — recording starts when you deploy, stops when you return to lobby
4. Stats extracted automatically (kills, deaths, loot, map, spawn, shell, loadout)
5. Narrative report + highlight clips generated asynchronously
6. Dashboard, maps, and run history update automatically
```

---

## TERMINAL

Your command center. Career stats at a glance — total runs, survival rate, K/D, total play time. Favorites show your most-used shell, weapon, map, and squad mate. Economy tracks total loot, average per run, best and worst. Recent runs feed in the center, vault value chart tracking your wealth over time.

![TERMINAL — Dashboard](docs/screenshots/terminal.png)

---

## RUN.LOG

Complete history of every run. Each row shows shell, map, spawn, PvE and PvP kills, deaths, revives, loot gained or lost, duration, and letter grade (S through F). Filters stack — narrow by outcome, grade, map, ranked mode, and favorites.

![RUN.LOG — Run History](docs/screenshots/run_log.png)

Expand any run for the full breakdown — squad, weapons, inventory value change, killed-by with full damage contributors, and auto-generated highlight clips with sprite sheet hover scrub. Built-in video player with custom clip editor — set IN/OUT markers, name your clip, instant stream copy from the original footage. AI debrief narrative at the bottom grades and recaps the run.

![RUN.LOG — Expanded Run](docs/screenshots/run_log_expanded.png)

---

## NEURAL.LINK

Two sections, **Shells** and **Runners**, both ranked by weighted performance score.

**Shells** shows the roster from the active Marathon detection profile alongside shells in your run history. Select a shell to see its recorded runs, survival rate, K/D, loot and combat totals. An em dash marks a stat with no readings. Sentinel joined the game on June 2, 2026. The bundled profile also includes Bishop, scheduled for December 8, 2026 with Symbiosis. [Sentinel launch](https://press.bungie.com/Marathon-Season-2-is-live-now) · [Bishop announcement](https://www.bungie.net/7/en/News/Article/symbiosis_open_play_week_crew_up)

**Runners** — your top 7 squad mates. Per-mate stats show how your survival rate and loot change when you play together.

![NEURAL.LINK — Shells + Squad](docs/screenshots/neural_link.png)

---

## MAPS

Each map has its own page with interactive spawn markers, per-map stats (runs, survival rate, K/D, total time), a scrollable spawn point list, and map-wide breakdowns for favorites, economy, combat, and time. Spawn coordinates are extracted from the deployment loading screen and matched to map locations — every run's stats automatically accumulate at the spawn point you deployed from.

![PERIMETER — Spawn Map](docs/screenshots/perimeter.png)

Hover any spawn marker for per-spawn stats — survival rate, win streak, loot averages, kill counts, favorite weapon and shell. Also shows your top enemy from runs at that spawn.

![DIRE MARSH — Per-Spawn Stats](docs/screenshots/dire_marsh.png)

New spawns are detected automatically and staged in the top-left bracket as uncharted markers. Drag them onto the map, rename them, and save. Future runs with matching coordinates will automatically log to that spawn.

![OUTPOST — Uncharted Spawn Staging](docs/screenshots/outpost.png)

---

## UPLINK

AI tactical advisor and session tracker. Every time you launch the app and play, a new session is created. UPLINK generates a briefing for each session — how many runs, survival rate, trends vs your career baseline, and alerts when you're performing above or below average. Charts track survival rate, loot, and runner eliminations across sessions. Terminal-style chat interface — ask UPLINK anything about your stats and it queries your database directly.

![UPLINK — AI Tactical Advisor](docs/screenshots/uplink.png)

---

## DETECT.EXE

Where the magic happens. The detection engine watches your game, auto-records every run from deployment to lobby, and feeds recordings into the processing pipeline — stats, narrative, and highlight clips, all hands-free. Just play.

![DETECT.EXE — Live Capture](docs/screenshots/detect_exe.png)

A lightweight, always-on-top **HUD overlay** mirrors capture status while you play — enable it in SYS.CONFIG, pick a corner, set size and opacity. The optional **GAME GUARD** can hide the full dashboard when an actual run recording starts, leaving capture and the HUD running without continuously compositing the main Electron window. Losing focus, taking a screenshot, or switching to another app never hides the dashboard.

---

## SYS.CONFIG

**STATS ONLY** captures result screenshots without recording video or audio.
Choose **LOW** resource mode to share one background worker across scorecards,
highlight analysis and previews. Queued scorecards get priority before a new
highlight job starts. LOW also selects the full-game processing guard. Worker
changes take effect after restarting the app.
For supported background video decoding on a multi-GPU Windows PC, **BALANCED**
requests the high-performance adapter unless Windows has a saved graphics
preference for RunLog or its media tools. **LOW** initially uses the Windows default.
In **LOW**, **BACKGROUND VIDEO DECODER → INTEGRATED GPU** restricts supported
video analysis to an integrated GPU identified by Windows. RunLog uses the CPU
if that GPU or its decoder becomes unavailable, or a Windows graphics setting
requests high performance or a specific adapter. This choice applies to new
background media jobs. On supported Radeon HEVC recordings, RunLog reads the
frames needed for HUD analysis and scrub previews together. The clip thumbnail
cache can use up to 512 MiB of temporary disk space during that analysis and is
released when the job ends. If space is tight, RunLog builds previews directly
from the saved clips.
With **PROCESSING GUARD → RUN ONLY**, a background scorecard job keeps its
completed readings and waits during the match. A Windows OCR call can finish
before it pauses. In LOW mode with a supported Tesseract 5 installation,
RunLog stops its Tesseract helper and retries the interrupted crop after capture
ends. Highlight analysis also pauses between samples. If FFmpeg is
extracting scorecard frames, cutting a clip, or making a preview, RunLog stops
the current operation and retries it after the match. Completed batches and
finished clips stay with the job.
**FULL GAME** waits until Marathon closes. DETECT.EXE shows which job is
paused. Restarting RunLog retries unfinished jobs from saved evidence.
Queued scorecards share one model process if they need the heavier offline
number reader. RunLog releases that process at a guarded match start or when
the scorecard queue drains. LOW mode uses the lighter readers.
Both guards keep live detection running so RunLog can recognize the end of the
match and save the scorecard. In video mode, recording also continues at the
configured resolution, frame rate and bitrate.
Set **PLAYER TAG** to your full gamertag so multi-player result panels can be
associated with your own column.

Result fields retain their supporting screenshot and recognized text. Expand a
run to review uncertain values or correct them. Explicit zero and unreadable
values remain distinct, and saved corrections survive reprocessing.
When screenshots disagree, open the field and select a reading to inspect its
crop before saving a correction. Identical screenshot files count once.

Local shell identification checks for a labeled shell name in captured text.
If the shell remains unknown or a reading is wrong, expand the run in
**RUN.LOG** and select **CHANGE SHELL**. The correction updates the run and
its shell statistics.

**DETECTION PROFILE** imports validated Marathon layout and label updates from
JSON and can restore the previous profile. The same profile supplies the native
capture regions and the DETECT.EXE diagnostic overlays. Full-frame label matching
can recover moved or scaled result panels. Unrecognized or conflicting fields
remain available for review.

If lifecycle controls move outside the normal regions, a bounded full-frame
Windows OCR pass can locate exact anchors with supporting menu/report context.
It uses fresh cached previews, runs at most once every ten seconds, and does not
infer deployment from a map name in a news card. Profile aliases still need an
update when the game's wording changes.

Everything tunable in one place. Sections:

- **REC.CONFIG** — encoder (HEVC/H.264), bitrate, FPS, resolution (native/1440p/1080p/720p), game-audio capture on/off
- **PROC.CONFIG** — Phase 1/2 concurrency, auto-process toggles, game-impact guard, and hardware acceleration for the dashboard and supported video scans. Restart RunLog to apply dashboard and worker-count changes.
- **STOR.CONFIG** — move recordings, clips, and screenshots to any folder with one-click migration
- **PROC.MODE** — ALPHA (local, free, offline), HYBRID (local-first with Claude fallback), or CLAUDE (API/CLI only)
- **HUD.OVERLAY** — on/off, corner, size, opacity, live preview
- **AUTH.CONFIG** — API key or Claude CLI, per-model selection for capture and UPLINK (Sonnet/Haiku)

---

## Under the Hood

### Capture Engine
- **Rust binary** (`runlog-recorder.exe`) — Windows Graphics Capture API with GPU-based video encoding
- **MediaFoundation encoding** — GPU HEVC/H.264, configurable up to 60fps / native 4K. Defaults are 1440p30; 720p30 and STATS ONLY reduce capture work. Actual overhead depends on the system.
- **Window capture by default** — Windows Graphics Capture targets Marathon. Experimental desktop capture requires an explicit developer opt-in.
- **Game-only audio** — optional WASAPI per-process loopback records Marathon on the video clock. Where Windows omits the audio device position, RunLog uses consecutive packet timestamps to preserve silent gaps when the game stops and restarts its audio stream. If process capture is unavailable, RunLog shows a warning and keeps audio off.
- **Match boundaries** — RunLog can recognize a loading card by its map name and access labels even if it missed READY UP. A confirmed next loading card can close the previous results capture and start a separate recording.
- If a static loading card stops delivering frames after a recording request, the recorder refreshes its capture of the same Marathon window once. The new recording begins with a newly acquired frame.
- **Capture cadence** — on Windows versions that support changing the capture interval, menus and stats-only tracking request at most 5 frames per second. Native video recording requests its configured rate. DETECT.EXE shows the capture limit separately from measured capture and encoder FPS.
- **Async detection** — the recorder retains an owned GPU snapshot; a bounded worker reads and crops it independently of future capture callbacks. Initial and resized windows receive a seed snapshot. Screenshots can complete on static scenes, and older queued images cannot replace newer geometry.
- **Per-phase screenshots** — READY UP, RUN, DEPLOYING phases captured for shell/loadout identification
- **Recovery** — size/device changes produce recoverable recording segments. Raw media and clock metadata remain available while a compatible review video is prepared.
- **Backend ownership** — the capture backend can survive an interface crash and reconnect using a user-protected credential. Startup leaves an unresponsive running backend untouched; update shutdown verifies ownership and waits for capture finalization.

### Processing Modes
runlog.exe ships with three interchangeable processors, swappable at any time in SYS.CONFIG:

- **ALPHA (default)** — fully local. Windows OCR locates labels and values, with bounded numeric-reading fallbacks, rule-based grading, and audio/kill-feed hints for highlights. Unreadable values and unsupported shell classifications remain unconfirmed. Processing time depends on hardware and evidence.
- An optional local Tesseract installation helps with difficult result-screen digits. This extra reading happens when extracting saved evidence. Live menu and deployment detection use Windows OCR.
- **HYBRID** — runs ALPHA first and can use Claude for unresolved fields. API cost depends on the configured model and submitted evidence.
- **CLAUDE** — API/CLI extraction with validated structured results. Video requests use bounded, timestamped image samples rather than uploading the whole MP4. Unsupported or conflicting values remain unconfirmed; model identifiers are configurable.

### Highlight Clips
- On Windows, guarded jobs can use the GPU video decoder for supported 8-bit H.264 and HEVC recordings. RunLog keeps the same HUD timestamps, thumbnail filters and JPEG quality. If acceleration is disabled or unavailable, the job uses software decoding.
- Candidate clips generated in Phase 2 from supported combat and outcome evidence
- Signal-guided — kill-feed OCR and game-audio energy provide timing hints; these are not ground-truth labels and can miss events
- Custom clip editor with IN/OUT markers on any video
- Stream copy avoids re-encoding; cut boundaries depend on the source's keyframes
- Sprite sheets for hover scrub preview on every clip

---

## Tech Stack

| Layer | Tech |
|---|---|
| Desktop | Electron |
| Frontend | React + TypeScript + Vite |
| Styling | Tailwind CSS |
| State | Zustand |
| Charts | Recharts |
| Backend | Python FastAPI |
| Database | SQLite (local-first, auto-backup) |
| AI | Claude API (Sonnet/Haiku) or Claude CLI |
| Capture | Rust (WGC + MediaFoundation HEVC/H.264) |
| Audio | WASAPI per-process loopback (game-only) |
| OCR | winocr (Windows.Media.Ocr) |
| Video | FFmpeg |

---

## Getting Started

### One-Click Install

```
1. Clone this repo
2. Double-click install.bat
3. Wait for dependency preparation, build, and verification to finish
4. Double-click the runlog.exe shortcut to launch
```

The compiled application includes a private Python runtime, CPU dependencies,
FFmpeg/ffprobe, and offline English OCR models. It does not need a global Python
installation. Building from source prepares private tools and requires Visual
Studio C++ Build Tools plus a Windows SDK. The installer verifies a staged build
and requests owned capture shutdown before replacing the previous application.

### Authentication

The default **ALPHA** processor runs entirely offline — no account, no key, no Claude needed.

To enable HYBRID or CLAUDE modes, open **SYS.CONFIG → AUTH.CONFIG** and pick a provider with the **AI.PROVIDER** toggle:

1. **API Key** — Paste your Anthropic API key, tested before saving
2. **Claude CLI** — Install Claude Code (`npm install -g @anthropic-ai/claude-code`), log in via the in-app LOGIN button or `claude login` in terminal. Uses your Claude subscription, no API tokens needed. Version detection and one-click updates built in.

If only one method is configured, it auto-selects. If the preferred method fails, the other is used as fallback.

For a complete walkthrough of every feature, see the [User Guide](docs/user-guide.md).

### Development (Manual Setup)

If you prefer to set things up manually or want to run in dev mode:

```bash
# Backend
cd backend
pip install -r requirements.txt

# Build Rust recorder
cd backend/recorder
cargo build --release

# Frontend
cd frontend
npm install
```

```bash
# Terminal 1 — Backend
cd backend && RUNLOG_DEV=1 python run.py

# Terminal 2 — Frontend
cd frontend && npm run electron:dev
```

### Build

```bash
cd frontend && npm run dist
# Output in release/win-unpacked/
# The command fails if app.asar is missing dist/index.html, its entry assets,
# or the bundled runlog-recorder.exe.
```

For development verification during gameplay, use hidden software rendering at
5 FPS, one-thread test children, and sequential low-priority jobs. The prepared
`frontend/scripts/stage-package-low-impact.ps1` stages on one logical CPU and
preserves the existing release until verification and hidden functional QA pass.

---

## Local-First

- Default data location: `%APPDATA%/runlog/marathon/data/` — recordings, clips, and screenshots can be relocated to any folder via SYS.CONFIG → STOR.CONFIG (one-click migration)
- No accounts, no cloud sync, no telemetry
- Automatic database backups on startup (keeps last 7)
- Fully offline in ALPHA mode — AI only involved if you opt into HYBRID or CLAUDE
- Your API key stays on your machine
