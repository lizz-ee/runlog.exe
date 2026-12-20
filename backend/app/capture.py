"""
AutoCapture -- Automatic screen recording triggered by Marathon game state.

Architecture:
  Rust binary (runlog-recorder.exe) handles:
    - WGC window capture (Marathon only, privacy safe)
    - HEVC/H.264 encoding via MediaFoundation HW encoder (zero-copy GPU, 60fps 4K)
    - OCR region crops shipped as small base64 JPEGs via async double-buffered
      staging textures — the game's GPU pipeline is never stalled
    - Full preview frames at a slow cadence + on demand (frame_now)

  Python handles:
    - OCR game state detection (winocr) on the pre-cropped regions
    - Recording start/stop commands
    - Screenshot management
    - Processing pipeline (Sonnet analysis)

  Three OCR regions:
    OCR.DEPLOY  (center)  — map name on deployment screen → START recording + screenshots
    OCR.ENDGAME (upper)   — //RUN_COMPLETE banner → log timestamp for stats
    OCR.LOBBY   (bottom)  — READY_UP → save loadout screenshot | PREPARE → STOP recording

  Detection flow:
    READY_UP detected → save readyup_latest.jpg (loadout/shell screenshot)
    Map name detected → START RECORDING + move readyup to run folder + save deploy screenshot
    RUN_COMPLETE detected → log endgame timestamp (recording continues)
    PREPARE detected → STOP RECORDING → queue for processing
"""

import os
from collections.abc import Callable
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from .phase1_control import Phase1Cancelled, phase1_work
from .processing_control import ProcessingCancelled, checkpoint, processing_work
from datetime import datetime

from PIL import Image
import io
import json
import math
from datetime import timezone

from . import perf
from . import cli_registry
from .detection.ocr import (
    detect_crew_size,
    detect_game_state,
    detect_full_frame_state,
    detect_kill_feed,
    detect_map_variant,
    has_deployment_context,
)
from .rust_recorder import RustRecorder
from .audio_sidecar import AudioSidecarRecorder
from .game_profiles import get_game_profile

MAX_P1_WORKERS = 4   # Phase 1 (fast stats extraction) — unconstrained
MAX_P2_WORKERS = 1   # Phase 2 (video narrative + clips) — heavy, capped


class _DispatchQueue(queue.Queue):
    """Actual recording paths stay in the queue; optional work can wake its owner."""

    def __init__(self):
        super().__init__()
        self.activity = threading.Event()

    def put(self, item, block=True, timeout=None):
        super().put(item, block, timeout)
        self.activity.set()


class AutoCapture:
    """Automatic screen recorder driven by OCR game state detection."""

    def __init__(self, recordings_dir: str, clips_dir: str):
        self.recordings_dir = os.path.abspath(recordings_dir)
        self.clips_dir = os.path.abspath(clips_dir)
        os.makedirs(self.recordings_dir, exist_ok=True)
        os.makedirs(self.clips_dir, exist_ok=True)

        # State
        self._running = False
        self._recording = False
        self._starting_capture = False
        self._recording_start: float = 0
        self._recording_monotonic_start = 0.0
        self._observation_at = 0.0
        self._recording_path: str | None = None
        self._recording_lock = threading.RLock()
        self._capture_health_error: str | None = None
        self._low_submit_fps_since: float = 0.0
        self._recording_failure_latched: str | None = None
        self._capture_mode: str = "none"
        self._capture_kind = "video"
        self._capture_warning: str | None = None
        self._last_capture_input_health = "stopped"
        self._capture_started_at: str | None = None
        self._recording_options: dict = {}
        self._recording_segments: list[dict] = []
        self._recording_recoveries = 0
        self._evidence_cancel = threading.Event()
        self._postgame_deadline: float | None = None
        self._stats_burst_finished = False
        self._stats_captured = False

        # Rust recorder
        self._recorder = RustRecorder()
        self._audio = AudioSidecarRecorder()

        # Threads
        self._ocr_thread: threading.Thread | None = None
        self._dispatcher_thread: threading.Thread | None = None
        self._recorder_watchdog_thread: threading.Thread | None = None
        self._recorder_restart_lock = threading.RLock()
        self._executor: ThreadPoolExecutor | None = None

        # Latest detection frame (JPEG bytes) for /frame endpoint + OCR
        self._latest_frame: bytes | None = None
        self._frame_seq: int = 0
        self._frame_lock = threading.Lock()

        # Detection state
        self._last_detection: str | None = None
        self._endgame_timestamp: float | None = None
        self._scan_state: str = 'lobby'
        self._state_changed_at: float = 0
        # Kill feed dedup: normalized line -> seconds-into-recording last seen
        self._recent_kill_feed: dict[str, float] = {}
        self._selected_crew_size: int | None = None
        self._selected_crew_size_at: float = 0
        self._pending_transition: tuple[str, float] | None = None
        self._pending_transition_method: str | None = None
        self._loadout_frames: dict[str, bytes] = {}
        self._loadout_phase: str | None = None
        self._loadout_floor = 0.0
        self._loadout_seen_at: float | None = None
        self._last_full_frame_ocr_at: float | None = None
        self._last_full_frame_ocr_seq: int | None = None
        self._last_full_frame_ocr_captured_at: float | None = None
        self._last_detection_evidence: dict | None = None
        self._game_process_running = True

        # Processing queue + executors
        self._process_queue = _DispatchQueue()
        self._last_process_result: dict | None = None
        self._processing_items: list[dict] = []
        self._processing_lock = threading.Lock()
        self._p1_condition = threading.Condition()
        self._p1_generation = object()
        self._p1_paused: set[str] = set()
        self._p2_paused: set[str] = set()
        self._asset_lock = threading.Lock()
        self._asset_generating: set[str] = set()
        self._pending_full_previews: dict[str, tuple[object, Callable[[], None]]] = {}
        self._active_full_preview: str | None = None
        self._library_asset_executor: ThreadPoolExecutor | None = None
        self.resumed_count: int = 0
        self._p1_executor: ThreadPoolExecutor | None = None
        self._p2_executor: ThreadPoolExecutor | None = None

        # P2 gating — track active count, hold overflow in waiting list
        self._p2_active: int = 0
        self._p1_processing: set[str] = set()
        self._p2_processing: set[tuple[str, int]] = set()
        self._p2_retry_after: dict[tuple[str, int], float] = {}
        self._p2_active_lock = threading.Lock()
        self._p2_waiting: list[tuple[str, int]] = []  # [(filepath, run_id), ...]
        self._p2_max_workers: int = MAX_P2_WORKERS

        # Processing mode — "alpha" (local), "hybrid" (local + Claude fallback),
        # "claude" (network only). Used by the game-impact gate: claude-mode P1
        # uploads, so it must be held while the game is open like P2.
        self._processor_mode: str = "alpha"

        # Auto-run flags — can be paused via SYS.CONFIG
        self._auto_p1: bool = True   # submit to P1 pool automatically
        self._auto_p2: bool = True   # submit to P2 pool automatically after P1

        # Set once at start if recordings live on a spinning HDD (seek-thrash
        # stutter risk when shared with the game). Surfaced in status for the UI.
        self._storage_warning: str | None = None
        self._processing_guard_mode: str = "recording"
        self._p2_held: list[tuple[str, int]] = []  # items held when auto_p2 is off
        self._dismissed_files: set[str] = set()    # filenames dismissed from queue
        # Pre-load dismissed markers from clips dirs so they survive reboots
        try:
            for entry in os.listdir(self.clips_dir):
                run_dir = os.path.join(self.clips_dir, entry)
                if os.path.isdir(run_dir):
                    for f in os.listdir(run_dir):
                        if f.endswith(".mp4.dismissed"):
                            self._dismissed_files.add(f.replace(".dismissed", ""))
        except Exception:
            pass

    # -- Public API ----------------------------------------------------

    def start(self) -> dict:
        """Start detection and processing."""
        if self._running:
            return self.get_status()

        self._running = True
        self._reset_loadout(time.monotonic())
        print("[capture] Starting AutoCapture...")

        # Set Python process to below normal priority — detection is fast (winocr ~16ms),
        # so we don't need to compete with the game for CPU scheduling.
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentProcess()
            kernel32.SetPriorityClass(handle, 0x00004000)  # BELOW_NORMAL_PRIORITY_CLASS
            print("[capture] Python process priority: BELOW_NORMAL")
        except Exception as e:
            print(f"[capture] Could not set process priority: {e}")

        # Start Rust recorder
        if self._recorder.available:
            if self._recorder.start():
                self._capture_mode = "wgc"
                print("[capture] Rust recorder started")
            else:
                print("[capture] Rust recorder failed to start")
                self._capture_mode = "unavailable"
        else:
            print("[capture] runlog-recorder.exe not found")
            self._capture_mode = "unavailable"

        # Recorder lifetime belongs to the backend. The Rust WGC process exits
        # when Marathon closes; the watchdog re-arms its low-cost window wait
        # without relying on Electron or the React dashboard.
        self._recorder_watchdog_thread = threading.Thread(
            target=self._recorder_watchdog_loop,
            daemon=True,
            name="recorder-watchdog",
        )
        self._recorder_watchdog_thread.start()

        # Frame relay thread (gets OCR frames from Rust binary)
        threading.Thread(
            target=self._frame_relay, daemon=True, name="frame-relay"
        ).start()

        # OCR loop
        self._ocr_thread = threading.Thread(
            target=self._ocr_loop, daemon=True, name="ocr"
        )
        self._ocr_thread.start()

        # Processing pools — Phase 1 (fast) + Phase 2 (heavy)
        # Read worker counts from config, fall back to defaults
        from .api.settings_api import get_config_value
        p1_workers = get_config_value("p1_workers") or MAX_P1_WORKERS
        p2_workers = get_config_value("p2_workers") or MAX_P2_WORKERS
        self._auto_p1 = get_config_value("auto_p1") if get_config_value("auto_p1") is not None else True
        self._auto_p2 = get_config_value("auto_p2") if get_config_value("auto_p2") is not None else True
        self._processor_mode = get_config_value("processor_mode") or "alpha"
        guard_mode = get_config_value("processing_guard_mode") or "recording"
        self._processing_guard_mode = guard_mode if guard_mode in ("recording", "game", "off") else "recording"
        print(f"[capture] Auto-run: P1={self._auto_p1}, P2={self._auto_p2}")
        print(f"[capture] Processing guard: {self._processing_guard_mode}")
        p1_workers = self._create_processing_pools(p1_workers, p2_workers, get_config_value("resource_mode"))
        self._dispatcher_thread = threading.Thread(
            target=self._dispatcher_loop, args=(p1_workers,), daemon=True, name="dispatcher"
        )
        self._dispatcher_thread.start()

        # One-time storage-drive check — warn if recordings live on a spinning HDD
        # (seek-thrash stutter risk if it's the same drive the game streams from).
        try:
            if perf.storage_incurs_seek_penalty(self.clips_dir):
                self._storage_warning = (
                    "Recordings are on a spinning HDD — if it's the same drive the "
                    "game streams from, expect occasional stutter. Move recordings to "
                    "an SSD or a second drive in SYS.CONFIG > STOR.CONFIG."
                )
                print(f"[capture] STORAGE WARNING: {self._storage_warning}")
        except Exception:
            pass

        # Auto-resume unprocessed recordings (after executors are ready)
        self._resume_unprocessed()

        self._broadcast_status()
        return self.get_status()

    def _create_processing_pools(self, p1_workers: int, p2_workers: int, resource_mode: str) -> int:
        if resource_mode == "low":
            # Separate one-thread pools still overlap full scorecard images and
            # a hardware decoder. Include library previews requested before
            # detection started in the same execution slot.
            with self._asset_lock:
                worker = self._library_asset_executor
                self._library_asset_executor = None
                if worker is None:
                    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture-processor",
                                                initializer=perf.eco_qos_init)
            self._p1_executor = self._p2_executor = worker
            self._p2_max_workers = 1
            print("[capture] LOW processing pool: one shared worker")
            return 1
        self._p1_executor = ThreadPoolExecutor(
            max_workers=p1_workers, thread_name_prefix="p1-processor", initializer=perf.eco_qos_init)
        self._p2_executor = ThreadPoolExecutor(
            max_workers=p2_workers, thread_name_prefix="p2-processor", initializer=perf.eco_qos_init)
        self._p2_max_workers = p2_workers
        print(f"[capture] Processing pools: P1={p1_workers} workers, P2={p2_workers} workers")
        return p1_workers

    @staticmethod
    def _release_ocr_model():
        # A capture transition can signal either disposable OCR reader without
        # importing its controller or waiting for model inference on this thread.
        release = getattr(sys.modules.get(f"{__package__}.alpha.easyocr_worker"), "release", None)
        if release is not None:
            release()

    def stop(self) -> dict:
        """Stop everything."""
        with self._p1_condition:
            self._running = False
            self._p1_generation = object()
            self._p1_condition.notify_all()
        self._release_ocr_model()
        with self._asset_lock:
            # Unstarted previews are reconstructible from the saved recording.
            # Removing their reservations lets Run History request them after stop.
            self._asset_generating.difference_update(self._pending_full_previews)
            self._pending_full_previews.clear()
            if self._library_asset_executor:
                self._library_asset_executor.shutdown(wait=False)
                self._library_asset_executor = None

        if self._recording:
            self._stop_recording()

        with self._recorder_restart_lock:
            self._recorder.stop()

        # Clear stale frame so detection feed shows "AWAITING SIGNAL" instead of frozen game screen
        with self._frame_lock:
            self._latest_frame = None
        self._last_detection = None

        if self._executor:
            self._executor.shutdown(wait=False)
        if self._p1_executor:
            self._p1_executor.shutdown(wait=False)
        if self._p2_executor and self._p2_executor is not self._p1_executor:
            self._p2_executor.shutdown(wait=False)

        for thread in [self._ocr_thread, self._dispatcher_thread, self._recorder_watchdog_thread]:
            if thread and thread.is_alive():
                thread.join(timeout=5)

        print("[capture] AutoCapture stopped.")
        self._broadcast_status()
        return self.get_status()

    def _recording_status(self) -> dict:
        recording_seconds = 0
        if self._recording and self._recording_start:
            recording_seconds = time.time() - self._recording_start
        progress_age = None
        if self._recorder.recording_last_progress_at:
            progress_age = max(
                0.0, time.monotonic() - self._recorder.recording_last_progress_at
            )
        if not self._recording:
            recording_health = "idle"
        elif self._recorder.recording_interrupted_reason:
            recording_health = "recovering"
        elif self._capture_kind == "stats":
            recording_health = "healthy"
        elif self._recorder.recording_state == "starting":
            recording_health = "starting"
        elif progress_age is not None and progress_age > 8:
            recording_health = "stalled"
        elif (
            recording_seconds > 4
            and self._recorder.recording_submitted_fps_recent < 10
        ):
            recording_health = "degraded"
        else:
            recording_health = "healthy"

        return {
            "active": self._running,
            "recording": self._recording,
            "recording_seconds": round(recording_seconds, 1),
            "recording_backend": "stats" if self._recording and self._capture_kind == "stats" else self._recorder.recording_backend,
            "tracking_mode": self._capture_kind,
            "recording_health": recording_health,
            "recording_submitted_fps_recent": round(self._recorder.recording_submitted_fps_recent, 1),
            "recording_progress_age": round(progress_age, 1) if progress_age is not None else None,
            "window_found": self._recorder.window_name is not None,
            "last_detection": self._last_detection,
            "queue_size": self._process_queue.qsize(),
        }

    def get_desktop_status(self) -> dict:
        """Only the fields used by the HUD, power blocker and quit dialog."""
        status = self._recording_status()
        with self._processing_lock:
            status["processing_items"] = [
                {"file": item["file"], "status": item["status"]} for item in self._processing_items
            ]
        return status

    def get_status(self) -> dict:
        with self._p1_condition:
            paused = self._p1_paused.copy()
            highlights_paused = self._p2_paused.copy()
        input_health, frame_age, input_error = self._capture_input_status()
        with self._processing_lock:
            items = [
                {
                    "file": i["file"],
                    "paused_for_gameplay": i["file"] in paused or i["file"] in highlights_paused,
                    "paused_phase": ("p2" if i["file"] in highlights_paused else
                                     "p1" if i["file"] in paused else None),
                    "status": i["status"],
                    "run_id": i["run_id"],
                    "duration_seconds": i.get("duration_seconds"),
                    "created_at": i.get("created_at"),
                    "thumbnail": i.get("thumbnail"),
                    "detail": i.get("detail"),
                    "file_size_mb": i.get("file_size_mb"),
                    "p1_failed": i.get("p1_failed"),
                    "p2_failed": i.get("p2_failed"),
                    "loading_screen_found": i.get("loading_screen_found"),
                    "stats_tab_found": i.get("stats_tab_found"),
                    "loadout_tab_found": i.get("loadout_tab_found"),
                }
                for i in self._processing_items
            ]

        processing_phase = None
        for item in items:
            if item["status"] not in ("queued", "error"):
                processing_phase = item["status"]
                break

        status_counts = {}
        for item in items:
            s = item["status"]
            status_counts[s] = status_counts.get(s, 0) + 1

        with self._frame_lock:
            has_frame = self._latest_frame is not None
            preview_sequence = self._frame_seq
        profile = get_game_profile()
        return {
            **self._recording_status(),
            "recording_path": self._recording_path,
            "recording_state": "tracking" if self._recording and self._capture_kind == "stats" else self._recorder.recording_state,
            "capture_warning": self._capture_warning,
            "recording_recoveries": self._recording_recoveries,
            "profile_id": profile["id"],
            "profile_version": profile["version"],
            "recording_capture_fps": round(self._recorder.recording_capture_fps, 1),
            "recording_submitted_fps": round(self._recorder.recording_submitted_fps, 1),
            "recording_capture_fps_recent": round(
                self._recorder.recording_capture_fps_recent, 1
            ),
            "recording_captured_frames": self._recorder.recording_captured_frames,
            "recording_submitted_frames": self._recorder.recording_submitted_frames,
            "recording_dropped_frames": self._recorder.recording_dropped_frames,
            "processing_phase": processing_phase,
            "processing_items": items,
            "status_counts": status_counts,
            "resumed_count": self.resumed_count,
            "capture_mode": self._capture_mode,
            "capture_input_health": input_health,
            "capture_frame_age": round(frame_age, 1) if frame_age is not None else None,
            "capture_error": self._capture_health_error or self._recorder.last_error or input_error,
            "audio_capture_active": self._audio.active,
            "audio_capture_path": self._audio.path,
            "audio_capture_error": self._audio.error,
            "capture_resolution": f"{self._recorder.width}x{self._recorder.height}" if self._recorder.width else None,
            "wgc_delivery_cap_fps": self._recorder.wgc_delivery_cap_fps,
            "wgc_delivery_mode": self._recorder.wgc_delivery_mode,
            "has_frame": has_frame,
            "preview_sequence": preview_sequence,
            "last_detection_evidence": self._last_detection_evidence,
            "detection_count": 0,
            "last_result": self._last_process_result,  # protected by _processing_lock at write site
            "auto_p1": self._auto_p1,
            "auto_p2": self._auto_p2,
            "processing_guard_mode": self._processing_guard_mode,
            "processing_guard_active": self._processing_gate_active(),
            "pause_processing_while_game_running": self._processing_guard_mode == "game",
            "processing_paused_for_game": self._heavy_processing_blocked_by_game(),
            "processing_paused_for_recording": self._processing_guard_mode != "off" and self._recording,
            "storage_warning": self._storage_warning,
            "selected_crew_size": self._selected_crew_size,
        }

    def get_latest_frame_jpeg(self) -> bytes | None:
        with self._frame_lock:
            return self._latest_frame

    def _broadcast_status(self):
        """Push current status to all SSE clients."""
        try:
            from .api.sse import broadcast
            broadcast("capture_status", self.get_status())
        except Exception:
            pass

    # -- Frame relay (OCR frames from Rust binary) -------------------------

    def _capture_input_status(self) -> tuple[str, float | None, str | None]:
        """Read cached IPC receipt clocks without probing or restarting capture."""
        if not self._running:
            return "stopped", None, None
        if not self._recorder.is_running or self._recorder.window_name is None:
            return "waiting_for_game", None, None
        now = time.monotonic()
        payload_at = getattr(self._recorder, "last_payload_received_at", None)
        ready_at = getattr(self._recorder, "ready_received_at", None)
        if type(payload_at) in (int, float) and math.isfinite(payload_at):
            age = max(0.0, now - payload_at)
            if age >= 10.0:
                # WGC is change-driven: a static/occluded window can legitimately
                # retain its last payload without producing another callback.
                return "unchanged", age, None
            return "live", age, None
        if type(ready_at) in (int, float) and math.isfinite(ready_at):
            age = max(0.0, now - ready_at)
            if age >= 10.0:
                return "stalled", None, f"Marathon window is ready, but no capture frames arrived for {age:.1f}s"
        return "awaiting_frames", None, None

    def _broadcast_input_health_transition(self) -> bool:
        health, _age, _error = self._capture_input_status()
        if health == self._last_capture_input_health:
            return False
        self._last_capture_input_health = health
        self._broadcast_status()
        return True

    def _recorder_watchdog_loop(self):
        """Keep game discovery and run finalization independent of Electron."""
        while self._running:
            self._broadcast_input_health_transition()
            if self._recording and self._capture_kind == "video" and self._recorder.recording_interrupted_reason:
                self._recover_recording_segment()
                continue
            if self._recording and self._capture_kind == "video" and self._recorder.recording_state == "failed":
                reason = self._recorder.last_error or "Recording backend exited unexpectedly"
                print(f"[capture] HEALTH FAULT: {reason}")
                self._capture_health_error = reason
                self._stop_recording(failure_reason=reason)
                continue

            if self._finish_postgame_if_due():
                continue

            if (
                self._recording
                and self._capture_kind == "video"
                and self._recorder.recording_state == "recording"
                and self._recording_start
                # A confirmed result can legitimately stay still while we wait
                # for the scorecard. Its own deadline bounds this interval.
                and self._postgame_deadline is None
            ):
                elapsed = time.time() - self._recording_start
                last_progress = self._recorder.recording_last_progress_at
                progress_age = (
                    time.monotonic() - last_progress if last_progress else elapsed
                )
                recent_submit_fps = self._recorder.recording_submitted_fps_recent

                # A healthy 60fps capture reports once per second. Ten seconds
                # without a callback is a hard stall, not normal jitter.
                if elapsed > 12 and progress_age > 10:
                    reason = (
                        f"Capture callback stalled for {progress_age:.1f}s "
                        f"({self._recorder.recording_submitted_frames} frames submitted)"
                    )
                    print(f"[capture] HEALTH FAULT: {reason}")
                    self._capture_health_error = reason
                    self._stop_recording(failure_reason=reason)
                    continue

                # Sustained near-zero encoder throughput is equally unusable,
                # even if WGC callbacks themselves are still arriving.
                if elapsed > 15 and recent_submit_fps < 5:
                    if not self._low_submit_fps_since:
                        self._low_submit_fps_since = time.monotonic()
                    elif time.monotonic() - self._low_submit_fps_since > 15:
                        reason = (
                            "Encoder throughput stayed below 5 real fps for 15s "
                            f"(current {recent_submit_fps:.1f}fps)"
                        )
                        print(f"[capture] HEALTH FAULT: {reason}")
                        self._capture_health_error = reason
                        self._stop_recording(failure_reason=reason)
                        continue
                else:
                    self._low_submit_fps_since = 0.0

            if self._recorder.available and not self._recorder.is_running:
                with self._recording_lock:
                    with self._recorder_restart_lock:
                        if not self._running or self._recorder.is_running:
                            continue

                        if self._recording:
                            print("[capture] Marathon window closed during a run -- finalizing recording")
                            self._stop_recording()

                        self._recorder.stop()
                        with self._frame_lock:
                            self._latest_frame = None
                        self._last_detection = None
                        self._reset_loadout(time.monotonic())
                        self._scan_state = "lobby"
                        self._state_changed_at = time.time()

                        if self._running and self._recorder.start():
                            self._capture_mode = "wgc"
                            print("[capture] Recorder watchdog armed for the next Marathon window")
                        else:
                            self._capture_mode = "unavailable"
                        self._broadcast_status()
            if self._processing_guard_mode == "game":
                self._refresh_game_process_state()
            time.sleep(2)

        print("[capture] Recorder watchdog stopped.")

    def _frame_relay(self):
        """Relay full preview frames from Rust recorder to our frame store."""
        perf.set_thread_eco_qos()
        last_seq = -1
        while self._running:
            frame, seq = self._recorder.wait_for_frame(last_seq, timeout=1.0)
            if frame and seq != last_seq:
                last_seq = seq
                with self._frame_lock:
                    first_frame = self._latest_frame is None
                    self._latest_frame = frame
                    self._frame_seq += 1
                # Frame availability changes DETECT.EXE from INITIALIZING to a
                # live preview. Push that one-time state transition instead of
                # waiting for an unrelated detection event.
                if first_frame:
                    self._broadcast_status()
        print("[capture] Frame relay stopped.")

    def _get_fresh_frame(self, timeout: float = 2.0) -> bytes | None:
        """Request an on-demand full frame from the recorder and wait for it.

        Used when a detection hit needs a screenshot — full preview frames
        normally arrive on a slow cadence, so we ask for a fresh one instead
        of saving a stale frame. Falls back to the latest cached frame on
        timeout.
        """
        _, start_seq = self._recorder.get_latest_native_frame()
        self._recorder.request_full_frame()
        deadline = time.monotonic() + timeout
        while self._running and time.monotonic() < deadline:
            frame, seq = self._recorder.wait_for_native_frame(start_seq, timeout=0.2)
            if seq != start_seq:
                return frame
        return None

    # -- OCR loop (state machine) ------------------------------------------
    # States: lobby → deploy → endgame → postgame → lobby
    # Each state scans ONE region for maximum speed (~300ms per detection)

    # State timeouts — fall back to lobby if stuck too long
    _STATE_TIMEOUTS = {
        'deploy': 180,
        'endgame': 1800,  # 30min without RUN_COMPLETE → game crashed or alt-tabbed
        'postgame': 45,   # Stats screen should appear quickly after RUN_COMPLETE
    }

    def _finish_postgame_if_due(self) -> bool:
        deadline = self._postgame_deadline
        if deadline is None or (not self._stats_burst_finished and time.monotonic() < deadline):
            return False
        with self._recording_lock:
            if not self._recording or self._postgame_deadline != deadline:
                return False
            self._stop_recording_locked()
            return True

    def _full_frame_anchor_fallback(self) -> dict | None:
        """Read a fresh cached preview at most once per ten seconds after ROI misses."""
        now = time.monotonic()
        if self._last_full_frame_ocr_at is not None and now - self._last_full_frame_ocr_at < 10:
            return None
        if not self._recorder.is_running or self._recorder.window_name is None:
            return None
        # Snapshot bytes, sequence and acquisition time together; never request a GPU frame.
        with self._recorder._frame_lock:
            frame = self._recorder._latest_frame
            seq = self._recorder._frame_seq
            captured_at = self._recorder.frame_captured_at
        if (not frame or seq == self._last_full_frame_ocr_seq
                or captured_at == self._last_full_frame_ocr_captured_at
                or type(captured_at) not in (int, float) or not math.isfinite(captured_at)
                or not 0 <= now - captured_at <= 3):
            return None
        try:
            with Image.open(io.BytesIO(frame)) as image:
                image.load()
                self._last_full_frame_ocr_at = now
                self._last_full_frame_ocr_seq = seq
                self._last_full_frame_ocr_captured_at = captured_at
                result = detect_full_frame_state(image)
            if result and 0 <= time.monotonic() - captured_at <= 3:
                return {**result, "captured_at": captured_at}
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            print(f"[capture] Full-frame fallback image unavailable: {error}")
        return None

    def _ocr_loop(self):
        """OCR state machine — one region at a time.

        Consumes pre-cropped scan regions from the Rust recorder (lobby/deploy/
        endgame, ~18% of the frame's pixels). All readback on the Rust side is
        async double-buffered staging, so detection never stalls the game's GPU
        pipeline — in menus or in game. Full frames only ship on a slow cadence
        for the UI and are requested on demand when a save needs one.
        """
        perf.set_thread_eco_qos()  # live detection rides E-cores, yields to the game
        last_seq = -1
        self._scan_state = 'lobby'  # lobby | deploy | endgame | postgame
        self._state_changed_at = time.time()
        deploy_cycle = 0
        endgame_cycle = 0
        crew_probe_cycle = 0

        while self._running:
            # ---- Acquire region crops -----------------------------------------
            regions_jpeg, seq, captured_at = self._recorder.wait_for_regions(
                last_seq, timeout=1.0, with_timestamp=True)
            if not self._running:
                break
            if not regions_jpeg or seq == last_seq:
                if self._finish_postgame_if_due():
                    continue
                # A first static callback can deliver its preview after its regions.
                # A missing/new-region timeout must not suppress that fresh preview.
                if self._running:
                    self._handle_detection(self._full_frame_anchor_fallback())
                continue
            last_seq = seq
            self._observation_at = captured_at
            if not 0 <= time.monotonic() - captured_at <= 3:
                if not self._finish_postgame_if_due():
                    self._handle_detection(self._full_frame_anchor_fallback())
                continue
            regions: dict[str, Image.Image] = {}
            for name, data in regions_jpeg.items():
                try:
                    # PIL reads the header now and decodes pixels only if this
                    # tick's detector actually uses the crop.
                    regions[name] = Image.open(io.BytesIO(data))
                except (OSError, ValueError, Image.DecompressionBombError) as error:
                    print(f"[capture] Invalid {name} region: {error}")

            # ---- State timeout ------------------------------------------------
            timeout = self._STATE_TIMEOUTS.get(self._scan_state)
            if timeout and self._postgame_deadline is None and (time.time() - self._state_changed_at) > timeout:
                old_state = self._scan_state
                if old_state == 'deploy':
                    with self._recording_lock:
                        self._reset_loadout(captured_at)
                self._scan_state = 'lobby'
                self._state_changed_at = time.time()
                print(f"[capture] State timeout: stuck in '{old_state}' for >{timeout}s, falling back to lobby")
                if self._recording and old_state in ('endgame', 'postgame'):
                    print(f"[capture] Stopping orphaned recording due to timeout")
                    self._stop_recording()
                    continue
                self._recorder.set_detection_state('lobby')

            # ---- Deploy cancel check (every 5th cycle) ------------------------
            if self._scan_state == 'deploy':
                deploy_cycle += 1
                if deploy_cycle % 5 == 0:
                    lobby_result = detect_game_state({k: v for k, v in regions.items() if k != 'deploy'}, scan_mode='lobby')
                    if lobby_result and lobby_result['type'] == 'in_run':
                        if 0 <= time.monotonic() - captured_at <= 3:
                            self._handle_detection({**lobby_result, "captured_at": captured_at})
                        self._finish_postgame_if_due()
                        continue
                    if lobby_result and lobby_result['type'] in (
                        'prepare', 'select_zone', 'ready_up', 'searching',
                    ):
                        if not 0 <= time.monotonic() - captured_at <= 3:
                            continue
                        self._handle_detection({**lobby_result, "captured_at": captured_at})
                        self._finish_postgame_if_due()
                        deploy_cycle = 0
                        continue
            else:
                deploy_cycle = 0

            # ---- Endgame escape check (every 5th cycle) -----------------------
            # If RUN_COMPLETE was never detected and the player is back in lobby,
            # the state machine would be stuck in 'endgame' for 30 minutes.
            # Check the lobby region periodically as an escape hatch.
            if self._scan_state == 'endgame':
                endgame_cycle += 1
                if endgame_cycle % 5 == 0:
                    lobby_result = detect_game_state({k: v for k, v in regions.items() if k != 'deploy'}, scan_mode='lobby')
                    if lobby_result and lobby_result['type'] in (
                        'prepare', 'select_zone', 'ready_up', 'searching',
                    ):
                        print(f"[capture] Lobby re-detected ({lobby_result['type']}) while in endgame — missed RUN_COMPLETE, stopping recording")
                        endgame_cycle = 0
                        if 0 <= time.monotonic() - captured_at <= 3:
                            self._handle_detection({**lobby_result, "captured_at": captured_at})
                        continue
            else:
                endgame_cycle = 0

            # ---- Kill feed scan (during the run only) --------------------------
            # Logs combat timestamps to the .events sidecar so Phase 2 can
            # focus its frame extraction on confirmed fights. Hints only —
            # misses are harmless, and the scan is one ~16ms winocr call per
            # staged tick at below-normal priority.
            if self._recording and self._scan_state == 'endgame':
                self._scan_kill_feed(regions)

            # ---- OCR ---------------------------------------------------------
            # Read the collapsed SOLO/DUOS/TRIOS selector at a low idle cadence.
            # The dedicated crop is small, and this pass never runs in-match.
            if self._scan_state == 'lobby':
                crew_probe_cycle += 1
                if crew_probe_cycle % 3 == 0:
                    crew_size = detect_crew_size(regions.get('crew'))
                    if crew_size and crew_size != self._selected_crew_size:
                        self._selected_crew_size = crew_size
                        self._selected_crew_size_at = time.time()
                        print(f"[capture] Selected crew size: {crew_size}")
                        self._broadcast_status()
            else:
                crew_probe_cycle = 0

            result = detect_game_state(regions, scan_mode=self._scan_state)

            if result and 0 <= time.monotonic() - captured_at <= 3:
                result["captured_at"] = captured_at
            else:
                result = self._full_frame_anchor_fallback()

            if self._running:
                self._handle_detection(result)
                # A fresh acquisition can be the only view of the next map.
                # Apply it before the previous run's scorecard timeout closes
                # the file and potentially recycles the acquisition helper.
                self._finish_postgame_if_due()

        print("[capture] OCR loop stopped.")

    def _scan_kill_feed(self, regions: "dict[str, Image.Image]"):
        """OCR the kill feed crop and append new eliminations to the .events
        sidecar (JSONL: {"t": seconds_into_recording, "text": line}). Phase 2
        uses these as confirmed combat timestamps for smart frame extraction."""
        if not self._recording_path:
            return
        try:
            now = max(0.0, self._observation_at - self._recording_monotonic_start)
            # Region packets arrive in capture-time order. Expire the oldest
            # accepted hints even when this tick has no eliminations.
            while self._recent_kill_feed:
                oldest = next(iter(self._recent_kill_feed))
                if now - self._recent_kill_feed[oldest] < 15:
                    break
                del self._recent_kill_feed[oldest]
            lines = detect_kill_feed(regions.get('killfeed'))
            if not lines:
                return
            new_events = []
            for line in lines:
                norm = ''.join(line.split()).upper()
                if norm in self._recent_kill_feed:
                    continue  # same feed entry still on screen
                self._recent_kill_feed[norm] = now
                new_events.append({"t": round(now, 1), "text": line})
            if new_events:
                import json
                with open(self._recording_path + ".events", "a", encoding="utf-8") as f:
                    for event in new_events:
                        f.write(json.dumps(event) + "\n")
                print(f"[capture] Kill feed: {len(new_events)} event(s) at {now:.0f}s")
        except Exception as e:
            print(f"[capture] Kill feed scan failed: {e}")

    _LOADOUT_PHASES = {"ready_up": "readyup", "run": "run", "deploying": "deploying"}

    def _reset_loadout(self, observed_at: float):
        self._loadout_frames.clear()
        self._loadout_phase = None
        self._loadout_floor = observed_at
        self._loadout_seen_at = None

    def _observe_loadout(self, phase: str, observed_at: float):
        """Keep at most one compressed preview per phase of this attempt."""
        if phase in ("prepare", "select_zone"):
            self._reset_loadout(observed_at)
            return
        if self._loadout_seen_at is not None and observed_at - self._loadout_seen_at > self._STATE_TIMEOUTS["deploy"]:
            self._reset_loadout(observed_at)
        if phase == "searching":
            self._loadout_seen_at = observed_at
            return
        if phase not in self._LOADOUT_PHASES:
            return
        # Going back from RUN/DEPLOYING to READY UP starts a new loadout.
        phases = tuple(self._LOADOUT_PHASES)
        if self._loadout_phase and phases.index(phase) < phases.index(self._loadout_phase):
            self._reset_loadout(observed_at)
        if phase != self._loadout_phase:
            # A cached preview from before this phase can show a different
            # shell even when it arrived just a fraction of a second ago.
            self._loadout_floor = max(self._loadout_floor, observed_at)
            self._loadout_phase = phase
        self._loadout_seen_at = observed_at
        with self._recorder._frame_lock:
            frame = self._recorder._latest_frame
            captured_at = self._recorder.frame_captured_at
        if frame and self._loadout_floor <= captured_at and 0 <= time.monotonic() - captured_at <= 3:
            self._loadout_frames[phase] = frame

    def _save_loadout(self, screenshots_dir: str):
        for phase, frame in self._loadout_frames.items():
            self._save_deploy_shot(screenshots_dir, self._LOADOUT_PHASES[phase], frame)
        self._reset_loadout(time.monotonic())

    def _save_deploy_shot(self, screenshots_dir: str, name: str, frame_jpeg: bytes):
        """Save the full frame and center crop, plus shell crops on DEPLOYING."""
        try:
            with open(os.path.join(screenshots_dir, f"{name}.jpg"), "wb") as f:
                f.write(frame_jpeg)
            # Center crop (39-61%w, 39-64%h) for coordinate readability
            with Image.open(io.BytesIO(frame_jpeg)) as img:
                w, h = img.size
                crop = img.crop((int(w * 0.39), int(h * 0.39), int(w * 0.61), int(h * 0.64)))
                crop.save(os.path.join(screenshots_dir, f"{name}_crop.jpg"), "JPEG", quality=85)
                if name == "deploying":
                    char = img.crop((int(w * 0.395), int(h * 0.10), int(w * 0.605), int(h * 0.43)))
                    char.save(os.path.join(screenshots_dir, "character_crop.jpg"), "JPEG", quality=90)
                    face = img.crop((int(w * 0.395), int(h * 0.43), int(w * 0.439), int(h * 0.581)))
                    face.save(os.path.join(screenshots_dir, "face_crop.jpg"), "JPEG", quality=90)
        except Exception as e:
            print(f"[capture] Deploy shot save failed ({name}): {e}")

    def _detect_buffered_map_variant(self) -> str | None:
        """Read the most advanced available loadout phase from this attempt."""
        frame = next(reversed(self._loadout_frames.values()), None)
        if frame:
            try:
                with Image.open(io.BytesIO(frame)) as image:
                    return detect_map_variant(image)
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                print(f"[capture] Buffered map variant probe failed: {error}")
        return None

    def _save_stats_shot(self, screenshots_dir: str, name: str, frame_jpeg: bytes):
        """Save a stats screenshot — full + wide crop (all columns, ELIMINATED through Run Time)."""
        try:
            with open(os.path.join(screenshots_dir, f"{name}.jpg"), "wb") as f:
                f.write(frame_jpeg)
            # Wide crop: all 3 player columns, from ELIMINATED banner to Run Time
            img = Image.open(io.BytesIO(frame_jpeg))
            w, h = img.size
            crop = img.crop((int(w * 0.03), int(h * 0.55), int(w * 0.97), int(h * 0.92)))
            crop.save(os.path.join(screenshots_dir, f"{name}_crop.jpg"), "JPEG", quality=95)
        except Exception as e:
            print(f"[capture] Stats shot save failed ({name}): {e}")

    def _capture_evidence_burst(self, screenshots_dir: str, kind: str):
        cancelled = self._evidence_cancel
        is_stats = kind == "stats"
        save = self._save_stats_shot if is_stats else self._save_deploy_shot

        def capture(number):
            if cancelled.is_set():
                return
            frame = self._get_fresh_frame()
            if frame:
                # Finalization sets this run's event under the same lock. A
                # frame that arrives after stop can never reach the old folder.
                with self._recording_lock:
                    if not cancelled.is_set():
                        save(screenshots_dir, f"{kind}_{number}", frame)

        def remaining():
            try:
                delays = (1.0, 1.5) if is_stats else (2.0, 2.0)
                for number, delay in enumerate(delays, start=2):
                    if cancelled.wait(delay):
                        return
                    capture(number)
            finally:
                if is_stats:
                    with self._recording_lock:
                        if not cancelled.is_set():
                            self._stats_burst_finished = True

        capture(1)
        if not cancelled.is_set():
            threading.Thread(target=remaining, daemon=True).start()


    def _handle_detection(self, result: dict | None):
        """Apply a lifecycle observation and retain the cue across a match boundary.

        Detection runs on region crops, so saves fetch a full frame on demand:
        the latest cached preview frame for static lobby screens (ready_up/
        run/deploying), or a fresh on-demand frame from the recorder for
        one-shot transitions (deploy/endgame/stats) where staleness matters.
        """
        if result and result.get("type"):
            # Serialize each accepted transition and its first evidence image
            # with watchdog recovery and finalization.
            with self._recording_lock:
                kind = result["type"]
                ending = self._recording and self._postgame_deadline is not None
                if ending and kind == "deploy":
                    if not has_deployment_context(result.get("text", "")):
                        return  # A map name can still be visible on the old report.
                    # One acquisition can be the first map card of the next
                    # run while the previous run's scorecard burst is closing.
                    with self._guard_recording_start():
                        self._stop_recording()
                        if not self._recording:
                            self._handle_detection_locked(result)
                    return
                if self._recording and (kind in ("prepare", "select_zone", "ready_up")
                                        or (kind == "searching" and self._scan_state == "endgame")):
                    self._stop_recording()
                    if self._recording:
                        return
                    self._reset_loadout(result.get("captured_at", time.monotonic()))
                self._handle_detection_locked(result)

    def _handle_detection_locked(self, result: dict):
        det_type = result["type"]
        method = result.get("method", "region_ocr")
        if method == "full_frame_anchor":
            self._observation_at = result["captured_at"]
        if not self._recording:
            self._observe_loadout(det_type, result.get("captured_at", time.monotonic()))

        # Confirmation comes from a second fresh crop, not a color threshold.
        if det_type in ('endgame', 'exfiltrated', 'eliminated'):
            observed_at = result.get("captured_at", self._recorder.regions_captured_at or time.monotonic())
            previous = self._pending_transition
            window = 15 if method == self._pending_transition_method == "full_frame_anchor" else 5
            self._pending_transition = (det_type, observed_at)
            self._pending_transition_method = method
            if previous is None or previous[0] != det_type or not 0 < observed_at - previous[1] <= window:
                return
        else:
            self._pending_transition = None
            self._pending_transition_method = None

        # A failed encoder stays failed for the rest of that run. Otherwise
        # recurring in-run HUD detections create a start/fail/restart loop.
        # A confirmed lobby/deployment transition arms the next run.
        if (
            not self._recording
            and det_type in ("prepare", "select_zone", "ready_up")
        ):
            self._recording_failure_latched = None

        # --- State transitions (simple toggle between 3 OCR regions) ---
        prev_state = self._scan_state
        started_now = False
        if det_type in ('searching', 'run', 'deploying', 'ready_up'):
            self._scan_state = 'deploy'    # Matchmaking started → watch for map name
        elif det_type in ('deploy', 'in_run'):
            if not self._recording:
                if det_type == 'in_run' and self._recording_failure_latched:
                    return
                if det_type == 'deploy':
                    self._recording_failure_latched = None
                self._start_recording()
                if not self._recording:
                    # The helper can disappear while OCR is reading the card.
                    # Keep looking for the start until a recording is open.
                    return
                started_now = True
            self._scan_state = 'endgame'
        elif det_type == 'endgame':
            # Ignore false endgame during deploy/loading — require at least 30s of recording
            if self._recording and (time.time() - self._recording_start) < 30:
                return  # Don't update last_detection either — prevents overlay showing RUN.COMPLETE prematurely
            if self._postgame_deadline is not None:
                return  # Repeated banners must not extend the same run.
            self._scan_state = 'postgame'  # Run complete → watch for stats screen
        elif det_type in ('exfiltrated', 'eliminated'):
            self._scan_state = 'lobby'     # Stats captured → watch lobby for PREPARE
        elif det_type in ('prepare', 'select_zone'):
            self._scan_state = 'lobby'

        # Only update last_detection AFTER guard checks pass
        self._last_detection_evidence = {"method": method, "captured_at": self._observation_at}
        self._last_detection = det_type
        if self._scan_state != prev_state:
            self._state_changed_at = time.time()
            self._recorder.set_detection_state(self._scan_state)

        # --- LATE ATTACH: begin recording if RunLog launched mid-match -------
        if det_type == 'in_run' and started_now:
            print("[capture] Opened recording from the active-run HUD")
            if self._recording_path:
                try:
                    from .main import get_or_create_session
                    with open(self._recording_path + ".session", "w") as f:
                        f.write(str(get_or_create_session()))
                    import json as _json
                    screenshots_dir = os.path.join(
                        os.path.dirname(self._recording_path),
                        "screenshots",
                    )
                    os.makedirs(screenshots_dir, exist_ok=True)
                    with open(os.path.join(screenshots_dir, "metadata.json"), "w") as f:
                        _json.dump({"late_attach": True}, f)
                    self._save_loadout(screenshots_dir)
                except Exception as e:
                    print(f"[capture] Failed to write late-attach metadata: {e}")
            return

        # --- DEPLOY: start the run and save its deployment and loadout evidence ---
        if det_type == 'deploy' and started_now:
            import json as _json
            map_name = result.get('map_name', 'Unknown')
            map_variant = result.get('map_variant')
            is_ranked = result.get('is_ranked', False)
            print(f"[capture] Opened recording for {map_name}{' (RANKED)' if is_ranked else ''}")

            # Write session marker alongside recording
            if self._recording_path:
                try:
                    from .main import get_or_create_session
                    with open(self._recording_path + ".session", "w") as f:
                        f.write(str(get_or_create_session()))
                except Exception as e:
                    print(f"[capture] Failed to write session marker: {e}")

            if self._recording_path:
                screenshots_dir = os.path.join(os.path.dirname(self._recording_path), "screenshots")
                os.makedirs(screenshots_dir, exist_ok=True)

                # Save authoritative deployment metadata for the processor.
                if map_name.upper() == 'DIRE MARSH':
                    # Read the buffered contract chip after the first video
                    # frame is secured. Variant metadata can wait for OCR.
                    map_variant = self._detect_buffered_map_variant() or map_variant
                # Variant is a separate dimension: map_name remains
                # "Dire Marsh" so the parent map can aggregate both.
                metadata = {
                    "map_name": map_name.title(),
                    "is_ranked": bool(is_ranked),
                }
                if map_variant:
                    metadata["map_variant"] = map_variant
                if (
                    self._selected_crew_size in (1, 2, 3)
                    and time.time() - self._selected_crew_size_at < 1800
                ):
                    metadata["squad_size"] = self._selected_crew_size
                    metadata["crew_size"] = {
                        1: "Solo",
                        2: "Duo",
                        3: "Trio",
                    }[self._selected_crew_size]
                with open(os.path.join(screenshots_dir, "metadata.json"), "w") as f:
                    _json.dump(metadata, f)

                self._capture_evidence_burst(screenshots_dir, "deploy")

                self._save_loadout(screenshots_dir)

        # --- ENDGAME: single screenshot + log timestamp ---
        elif det_type == 'endgame' and self._recording:
            elapsed = max(0.0, self._observation_at - self._recording_monotonic_start)
            self._endgame_timestamp = elapsed
            self._postgame_deadline = time.monotonic() + self._STATE_TIMEOUTS["postgame"]
            self._recorder.set_ocr_fast(True)
            print(f"[capture] RUN_COMPLETE at {elapsed:.1f}s into recording")

            # The banner is brief and the staged detection frame is a few
            # seconds old — grab a fresh full frame for the screenshot.
            frame_jpeg = self._get_fresh_frame()
            if self._recording_path and frame_jpeg:
                screenshots_dir = os.path.join(os.path.dirname(self._recording_path), "screenshots")
                os.makedirs(screenshots_dir, exist_ok=True)
                with open(os.path.join(screenshots_dir, "endgame.jpg"), "wb") as f:
                    f.write(frame_jpeg)
                print(f"[capture] Endgame screenshot saved")

                # Crop the damage widget (Neural Link Severed / death screen)
                try:
                    img = Image.open(io.BytesIO(frame_jpeg))
                    w, h = img.size
                    crop = img.crop((int(w * 0.74), int(h * 0.17), int(w * 0.97), int(h * 0.75)))
                    crop.save(os.path.join(screenshots_dir, "endgame_damage.jpg"), "JPEG", quality=95)
                    print(f"[capture] Endgame damage crop saved ({crop.size[0]}x{crop.size[1]})")
                except Exception as e:
                    print(f"[capture] Damage crop failed: {e}")

        # --- POSTGAME: stats screenshot (exfiltrated/eliminated) ---
        elif det_type in ('exfiltrated', 'eliminated') and self._recording and not self._stats_captured:
            self._stats_captured = True
            # Three two-second frame requests plus the 1s and 1.5s gaps fit
            # inside ten seconds. A completed burst can close on the next tick.
            self._postgame_deadline = time.monotonic() + 10.0
            self._recorder.set_ocr_fast(False)
            print(f"[capture] Detected {det_type.upper()} — saving stats screenshots (3-shot burst)")
            if self._recording_path:
                screenshots_dir = os.path.join(os.path.dirname(self._recording_path), "screenshots")
                os.makedirs(screenshots_dir, exist_ok=True)

                self._capture_evidence_burst(screenshots_dir, "stats")

        # --- SEARCHING: visual only, no action needed ---
        elif det_type == 'searching':
            pass

    # -- Recording management ------------------------------------------

    def _start_recording(self):
        """Serialize start transitions across OCR, watchdog, and API threads."""
        with self._recording_lock, self._guard_recording_start():
            return self._start_recording_locked()

    @contextmanager
    def _guard_recording_start(self):
        previous = self._starting_capture
        self._starting_capture = True
        try:
            if not previous and self._processing_gate_active("p1"):
                self._release_ocr_model()
            yield
        finally:
            self._starting_capture = previous
            if not previous:
                self._notify_p1_workers()

    def _start_recording_locked(self):
        """Start recording via Rust binary, using settings from config."""
        if self._recording:
            return
        if self._recording_failure_latched:
            print(
                "[capture] Recording start suppressed until the next lobby/deploy cycle: "
                f"{self._recording_failure_latched}"
            )
            return
        if not self._recorder.is_running:
            print("[capture] Cannot record — Rust recorder not running")
            return

        # Load recording settings from config
        from .api.settings_api import get_config_value
        encoder = get_config_value("encoder") or "hevc"
        bitrate_mbps = get_config_value("bitrate") or 20
        fps = get_config_value("fps") or 30
        resolution = get_config_value("resolution") or "1440p"
        audio_enabled = get_config_value("audio_capture")
        self._capture_kind = get_config_value("capture_mode") or "video"
        self._stats_captured = False
        self._evidence_cancel = threading.Event()
        self._postgame_deadline = None
        self._stats_burst_finished = False
        if audio_enabled is None:
            audio_enabled = True
        bitrate = int(bitrate_mbps) * 1_000_000
        # Map resolution preset → target_height. Width is computed Rust-side
        # using the live capture aspect ratio so ultrawide windows stay correct.
        target_height = {"native": None, "1440p": 1440, "1080p": 1080, "720p": 720}.get(resolution)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_tag = f"run_{timestamp}"
        filename = f"{run_tag}.stats.json" if self._capture_kind == "stats" else f"{run_tag}.mp4"
        # Record directly into the run's clips folder — no move needed later
        base_tag = run_tag
        index = 0
        while True:
            run_folder = os.path.join(self.clips_dir, run_tag)
            try:
                os.mkdir(run_folder)
                break
            except FileExistsError:
                index += 1
                run_tag = f"{base_tag}_{index}"
        filename = f"{run_tag}.stats.json" if self._capture_kind == "stats" else f"{run_tag}.mp4"
        os.makedirs(os.path.join(run_folder, "screenshots"), exist_ok=True)
        path = os.path.join(run_folder, filename)
        self._capture_started_at = datetime.now(timezone.utc).isoformat()
        self._capture_warning = None
        self._recording_recoveries = 0
        self._recording_segments = []
        self._recording_options = {"bitrate": bitrate, "encoder": encoder, "fps": fps, "target_height": target_height}

        if self._capture_kind == "stats":
            self._begin_stats_capture(path)
            return

        if self._recorder.start_recording(path, bitrate=bitrate, encoder=encoder, fps=fps, target_height=target_height):
            self._capture_health_error = None
            self._recording_failure_latched = None
            self._low_submit_fps_since = 0.0
            audio_path = path.replace(".mp4", "_audio.wav")
            native_started_at = self._recorder.recording_started_at or time.monotonic()
            if audio_enabled:
                self._audio.start(audio_path, video_started_at=native_started_at)
            else:
                self._audio.status.active = False
                self._audio.status.path = None
                self._audio.status.error = "disabled in settings"
            self._recording = True
            self._recording_start = time.time()
            self._recording_monotonic_start = native_started_at
            self._recording_path = path
            self._recording_segments = [{"path": filename, "offset_seconds": 0.0,
                                         "started_at": native_started_at, "geometry": dict(self._recorder.recording_geometry)}]
            self._recent_kill_feed = {}
            self._protect_match_from_processing()
            res_label = f"{resolution}" if target_height else "native"
            print(f"[capture] Recording to: {path} ({encoder.upper()}, {bitrate_mbps}Mbps, {fps}fps, {res_label})")
            if self._audio.active:
                print(f"[audio] Sidecar recording to: {audio_path}")
            elif not audio_enabled:
                print("[audio] Sidecar disabled in settings")
            self._broadcast_status()
        else:
            reason = (
                self._recorder.last_error or "Rust encoder did not acknowledge recording start"
            )
            print(f"[capture] Video unavailable, retaining screenshots: {reason}")
            self._begin_stats_capture(path.removesuffix(".mp4") + ".stats.json", warning=reason)

    def _protect_match_from_processing(self):
        """Give a newly started match priority over this app's previous run."""
        if not self._processing_gate_active():
            return
        try:
            active_encoder = self._recorder._direct_proc
            excluded = {active_encoder.pid} if active_encoder is not None else set()
            n = perf.background_inflight_decoders(os.getpid(), exclude_pids=excluded)
            if n:
                print(f"[capture] Match started — backgrounded {n} in-flight decoders")
        except Exception as error:
            print(f"[capture] Unable to background decoders: {error}")
        try:
            aborted = cli_registry.abort_all()
            if aborted:
                print(f"[capture] Match started — interrupted {aborted} background jobs for re-queue")
        except Exception as error:
            print(f"[capture] Unable to interrupt background jobs: {error}")

    def _begin_stats_capture(self, path: str, warning: str | None = None, *, keep_timeline=False, partial_recording=None):
        profile = get_game_profile()
        from .main import get_or_create_session
        metadata = {
            "state": "capturing", "game_id": profile["id"], "profile_version": profile["version"],
            "capture_mode": "stats", "started_at": self._capture_started_at or datetime.now(timezone.utc).isoformat(),
            "session_id": get_or_create_session(),
        }
        if warning:
            metadata["capture_warning"] = warning
        if partial_recording:
            metadata["partial_recording"] = os.path.basename(partial_recording)
        self._write_manifest(path, metadata)
        self._capture_kind = "stats"
        self._capture_warning = warning
        self._recording = True
        if not keep_timeline:
            self._recording_start = time.time()
            self._recording_monotonic_start = time.monotonic()
        self._recording_path = path
        self._capture_health_error = None
        self._recording_failure_latched = None
        self._recorder.last_error = None
        self._recorder.recording_interrupted_reason = None
        self._recorder.set_stats_active(True)
        if not keep_timeline:
            self._protect_match_from_processing()
        self._broadcast_status()

    def _save_segment_metadata(self, *, incomplete=False):
        if self._recording_path:
            self._write_manifest(self._recording_path + ".segments.json", {
                "schema_version": 1, "segments": self._recording_segments,
                "recoveries": self._recording_recoveries, "incomplete": incomplete,
            })

    def _recover_recording_segment(self):
        with self._recording_lock:
            if not self._recording or self._capture_kind != "video":
                return
            reason = self._recorder.recording_interrupted_reason
            can_resume = self._recorder.recording_interrupted_recoverable
            self._broadcast_status()
            result = self._recorder.stop_recording(timeout=20)
            if result and self._recording_segments:
                self._recording_segments[-1]["duration_seconds"] = result.get("duration")
            canonical = self._recording_path
            if result and result.get("finalized") and can_resume and self._recorder.is_running:
                number = len(self._recording_segments) + 1
                segment = os.path.splitext(canonical)[0] + f"_part_{number:03d}.mp4"
                while os.path.exists(segment):
                    number += 1
                    segment = os.path.splitext(canonical)[0] + f"_part_{number:03d}.mp4"
                if self._recorder.start_recording(segment, **self._recording_options):
                    started_at = self._recorder.recording_started_at
                    self._recording_segments.append({
                        "path": os.path.basename(segment), "started_at": started_at,
                        "offset_seconds": max(0.0, started_at - self._recording_monotonic_start),
                        "geometry": dict(self._recorder.recording_geometry),
                    })
                    self._recording_recoveries += 1
                    self._capture_warning = f"Recording recovered after {reason}"
                    self._low_submit_fps_since = 0
                    self._save_segment_metadata()
                    self._broadcast_status()
                    return
            self._save_segment_metadata(incomplete=True)
            self._audio.stop()
            self._recorder._send_command({"cmd": "stop"})
            partial = canonical if result and result.get("finalized") and os.path.exists(canonical) else None
            self._begin_stats_capture(
                canonical.removesuffix(".mp4") + ".stats.json", warning=f"Video interrupted: {reason}",
                keep_timeline=True, partial_recording=partial,
            )

    def _maybe_restart_idle_recorder(self):
        """Apply deferred settings and release retained encoder resources between matches."""
        if not self._running or self._recording or self._starting_capture:
            return
        fps_changed = getattr(self._recorder, "fps_restart_pending", False)
        recycle = getattr(self._recorder, "resource_restart_pending", False)
        if not (fps_changed or recycle):
            return
        if self._recorder.recording or (recycle and self._audio.active):
            return  # A native recording or timed-out audio writer is still active.
        self._recorder.fps_restart_pending = False
        try:
            reason = "release retained encoder handles" if recycle else "apply deferred fps change"
            print(f"[capture] Restarting idle recorder to {reason}")
            with self._recorder_restart_lock:
                self._recorder.stop()
                self._recorder.start()
        except Exception as e:
            print(f"[capture] Deferred recorder restart failed: {e}")

    def restart_recorder(self):
        """Apply process-level recorder settings through the backend owner."""
        with self._recording_lock:
            if not self._running:
                return False
            if self._recording or self._recorder.recording:
                self._recorder.fps_restart_pending = True
                return False
            with self._recorder_restart_lock:
                self._recorder.stop()
                return self._recorder.start()

    def _stop_recording(self, failure_reason: str | None = None):
        """Serialize stop/finalize transitions across every backend owner."""
        with self._recording_lock:
            return self._stop_recording_locked(failure_reason=failure_reason)

    def _stop_recording_locked(self, failure_reason: str | None = None):
        """Stop recording and queue the file for processing."""
        if not self._recording:
            return
        try:
            self._finalize_capture(failure_reason)
        finally:
            # A failed MP4 can still produce scorecards. Release older work
            # after this capture's recovery/queue step, including early exits.
            if not self._recording:
                self._release_held_phase2()

    def _finalize_capture(self, failure_reason: str | None):
        self._evidence_cancel.set()
        self._postgame_deadline = None
        self._stats_burst_finished = False
        self._reset_loadout(time.monotonic())
        if self._capture_kind == "stats":
            self._finish_stats_capture(failure_reason)
            return
        filepath = self._recording_path
        endgame_ts = self._endgame_timestamp
        wall_duration = (
            time.time() - self._recording_start if self._recording_start else 0.0
        )

        # Reset the RUN_COMPLETE fast-OCR mode. Rust only auto-clears it at the
        # next encoder start (possibly several runs away), so without this the
        # between-run menus keep shipping a full preview frame every ~0.5s
        # instead of ~2s — 4x the idle encode/base64/IPC work.
        self._recorder.set_ocr_fast(False)
        audio_path = self._audio.stop()
        stop_result = self._recorder.stop_recording(timeout=20.0)
        if stop_result is None:
            failure_reason = failure_reason or (
                self._recorder.last_error
                or "Recorder did not acknowledge MP4 finalization"
            )
            print(f"[capture] Finalization acknowledgement failed: {failure_reason}")
            # The native quit path owns the capture-control handle and attempts
            # one last graceful drain before its five-second kill fallback.
            with self._recorder_restart_lock:
                self._recorder.stop()

        if failure_reason:
            self._recording_failure_latched = failure_reason

        duration = float(
            (stop_result or {}).get("duration") or wall_duration
        )
        segment_duration = duration
        if len(self._recording_segments) > 1:
            self._recording_segments[-1]["duration_seconds"] = segment_duration
            self._save_segment_metadata(incomplete=bool(failure_reason))
            duration = wall_duration

        self._recording = False
        self._low_submit_fps_since = 0.0
        self._notify_p1_workers()
        self._drain_p2_waiting()
        self._recording_start = 0
        self._recording_monotonic_start = 0.0
        self._recording_path = None
        self._scan_state = 'lobby'
        self._recorder.set_detection_state('lobby')
        self._endgame_timestamp = None
        self._selected_crew_size = None
        self._selected_crew_size_at = 0

        if not filepath:
            print("[capture] No recording path, skipping.")
            self._maybe_restart_idle_recorder()
            return

        # Native writer and sidecar have finished; this is the between-match
        # restart point for deferred settings and driver-resource cleanup.
        self._maybe_restart_idle_recorder()

        if not os.path.exists(filepath):
            failure_reason = failure_reason or f"Recording file not found: {filepath}"
            self._capture_health_error = failure_reason
            print(f"[capture] {failure_reason}")
            self._queue_stopped_screenshots(filepath, duration, failure_reason)
            self._broadcast_status()
            return

        file_size = os.path.getsize(filepath)
        if file_size <= 0 or (stop_result and int(stop_result.get("frames", 0)) <= 0):
            failure_reason = failure_reason or (
                f"Recording too small ({file_size} bytes)"
            )

        if stop_result and not stop_result.get("finalized", True):
            failure_reason = failure_reason or (
                stop_result.get("error") or "Media Foundation failed to finalize the MP4"
            )

        if stop_result and duration >= 10:
            submitted_fps = float(stop_result.get("fps") or 0)
            captured_frames = int(stop_result.get("captured_frames") or 0)
            submitted_frames = int(stop_result.get("frames") or 0)
            capture_fps = captured_frames / segment_duration if segment_duration > 0 else 0
            submission_ratio = (
                submitted_frames / captured_frames if captured_frames > 0 else 0
            )

            # WGC is dirty-region driven: a 30-FPS menu or a user-capped
            # 30-FPS game legitimately supplies ~30 fresh surfaces even when
            # the output timeline is configured for 60. Reject an actual WGC
            # starvation instead of comparing source updates to that requested
            # timeline.
            if capture_fps < 10:
                failure_reason = failure_reason or (
                    f"Windows capture produced only {capture_fps:.1f} fresh fps"
                )
            elif captured_frames >= 10 and submission_ratio < 0.80:
                failure_reason = failure_reason or (
                    f"Encoder accepted only {submission_ratio * 100:.0f}% of captured frames "
                    f"({submitted_fps:.1f} submitted fps)"
                )

        if failure_reason:
            self._capture_health_error = failure_reason
            marker = filepath + ".capture_failed"
            try:
                import json
                with open(marker, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "reason": failure_reason,
                            "duration": duration,
                            "stop_result": stop_result,
                            "file_size": file_size,
                            "created_at": datetime.now().isoformat(),
                        },
                        f,
                        indent=2,
                    )
            except Exception as e:
                print(f"[capture] Could not write failure marker: {e}")
            print(
                f"[capture] Recording rejected by health checks: {failure_reason} "
                f"({file_size / (1024*1024):.1f}MB)"
            )
            self._queue_stopped_screenshots(
                filepath, duration, failure_reason,
                partial_recording=filepath if stop_result and stop_result.get("finalized") and file_size > 0 else None,
            )
            self._broadcast_status()
            return

        print(f"[capture] Recording complete: {duration:.0f}s ({file_size / (1024*1024):.1f}MB)")
        if audio_path:
            print(f"[audio] Sidecar complete: {audio_path} ({os.path.getsize(audio_path) / (1024*1024):.1f}MB)")
        elif self._audio.error:
            print(f"[audio] Sidecar unavailable: {self._audio.error}")

        # Save endgame timestamp for Phase 1
        if endgame_ts:
            try:
                with open(filepath + ".endgame", "w") as f:
                    f.write(str(round(endgame_ts, 1)))
                print(f"[capture] Endgame timestamp saved: {endgame_ts:.1f}s")
            except Exception:
                pass

        # Rust binary produces proper H.264 MP4 with faststart — no re-encode needed
        # Write encoded marker so processor doesn't try to re-encode
        try:
            file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
            with open(filepath + ".encoded", "w") as f:
                f.write(f"{file_size_mb:.1f}MB")
        except Exception:
            pass

        # Add to processing queue (this also kicks off thumbnail generation —
        # a second explicit call here would race a duplicate ffmpeg on the
        # same thumb file while the player is still in the lobby)
        self._add_processing_item(filepath, duration)
        self._process_queue.put(filepath)
        self._broadcast_status()

    # -- Processing queue tracking -------------------------------------

    @staticmethod
    def _write_manifest(path: str, metadata: dict):
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(metadata, stream, indent=2)
        os.replace(temporary, path)

    def _finish_stats_capture(self, failure_reason: str | None = None):
        path = self._recording_path
        duration = max(0, time.time() - self._recording_start)
        self._recorder.set_ocr_fast(False)
        self._recorder.set_stats_active(False)
        self._recorder.set_detection_state('lobby')
        self._recording = False
        self._notify_p1_workers()
        self._recording_start = 0
        self._recording_monotonic_start = 0.0
        self._recording_path = None
        self._scan_state = 'lobby'
        self._endgame_timestamp = None
        if path:
            with open(path, encoding="utf-8") as stream:
                metadata = json.load(stream)
            metadata.update(state="complete", duration_seconds=round(duration, 1))
            if failure_reason:
                metadata["capture_error"] = failure_reason
            self._write_manifest(path, metadata)
            self._add_processing_item(path, duration, skip_thumbnail=True)
            self._process_queue.put(path)
        self._maybe_restart_idle_recorder()
        self._drain_p2_waiting()
        self._broadcast_status()

    def _queue_stopped_screenshots(self, video_path: str, duration: float, reason: str, partial_recording=None):
        """Retain result evidence even when the requested video cannot be finalized."""
        from .main import get_or_create_session
        profile = get_game_profile()
        manifest = video_path.removesuffix(".mp4") + ".stats.json"
        metadata = {
            "state": "complete", "game_id": profile["id"], "profile_version": profile["version"],
            "started_at": self._capture_started_at or datetime.now(timezone.utc).isoformat(),
            "duration_seconds": duration, "session_id": get_or_create_session(), "capture_warning": reason,
        }
        if partial_recording:
            metadata["partial_recording"] = os.path.basename(partial_recording)
        self._write_manifest(manifest, metadata)
        self._capture_warning = reason
        self._add_processing_item(manifest, duration, skip_thumbnail=True)
        self._process_queue.put(manifest)

    def _add_processing_item(self, filepath: str, duration: float | None, skip_thumbnail: bool = False):
        """Add a recording to the processing items list immediately."""
        filename = os.path.basename(filepath)

        created_at = None
        try:
            ts_str = filename.replace("run_", "").replace(".stats.json", "").replace(".mp4", "")
            dt = datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
            created_at = dt.isoformat()
        except ValueError:
            pass

        # Get file size
        file_size_mb = None
        try:
            file_size_mb = round(os.path.getsize(filepath) / (1024 * 1024), 1)
        except Exception:
            pass

        with self._processing_lock:
            self._processing_items.append({
                "file": filename,
                "path": filepath,
                "status": "queued",
                "run_id": None,
                "duration_seconds": round(duration) if duration is not None else None,
                "created_at": created_at,
                "thumbnail": None,
                "file_size_mb": file_size_mb,
            })

        if not skip_thumbnail:
            self._generate_thumbnail(filepath, duration)

    def _generate_thumbnail(self, filepath: str, duration: float | None):
        """Publish the queue thumbnail from the same guarded pool as other media work."""
        from pathlib import Path
        from .highlight_media import write_media

        source = Path(filepath).absolute()
        if source.suffix.lower() != ".mp4":
            return
        thumb = source.with_name(source.stem + "_thumb.jpg")

        def generate():
            if not thumb.is_file() or thumb.stat().st_size <= 5000:
                endgame = source.parent / "screenshots" / "endgame.jpg"
                if endgame.is_file():
                    self._copy_endgame_thumbnail(endgame, thumb)
                elif source.is_file():
                    seek = max(1, int((duration or 0) * 0.5))
                    write_media(
                        ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-threads', '1',
                         '-filter_threads', '1', '-ss', str(seek), '-i', str(source),
                         '-frames:v', '1', '-vf', 'scale=384:-1', '-q:v', '5', '-threads', '1'],
                        thumb, timeout=15,
                    )
            if thumb.is_file() and thumb.stat().st_size > 5000:
                with self._processing_lock:
                    for item in self._processing_items:
                        if item["file"] == source.name:
                            item["thumbnail"] = thumb.name
                            break

        self._run_asset_job(thumb, generate, background=True, queue_filename=source.name)

    @staticmethod
    def _copy_endgame_thumbnail(image, thumb):
        import shutil
        import uuid
        temporary = thumb.with_name(f".runlog-{uuid.uuid4().hex}.jpg")
        try:
            shutil.copy2(image, temporary)
            temporary.replace(thumb)
        finally:
            temporary.unlink(missing_ok=True)

    def _update_processing_item(self, filepath: str, status: str, run_id: int | None = None, detail: str | None = None, p1_failed: bool | None = None, p2_failed: bool | None = None):
        filename = os.path.basename(filepath)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        status_changed = False
        with self._processing_lock:
            for item in self._processing_items:
                if item["file"] == filename:
                    old_status = item.get("status")
                    item["status"] = status
                    if run_id is not None:
                        item["run_id"] = run_id
                    if p1_failed is not None:
                        item["p1_failed"] = p1_failed
                    if p2_failed is not None:
                        item["p2_failed"] = p2_failed
                    if detail is not None:
                        item["detail"] = detail
                    elif status != old_status:
                        item.pop("detail", None)
                    # Track phase timestamps
                    if status != old_status:
                        status_changed = True
                        item["phase_started_at"] = now
                        if status == "extracting_frames":
                            item["p1_started_at"] = now
                        if status in ("phase1_done", "phase1_failed") and "p1_started_at" in item:
                            item["p1_ended_at"] = now
                        if status == "phase1_failed":
                            item["p1_failed"] = True
                        if status == "analyzing_gameplay":
                            item["p2_started_at"] = now
                        if status == "done" and "p2_started_at" in item:
                            item["p2_ended_at"] = now
                    break
        if status_changed:
            self._broadcast_status()

    def remove_processing_item(self, filename: str):
        """Remove a processing item by filename (after keep/delete)."""
        with self._processing_lock:
            self._processing_items = [
                i for i in self._processing_items if i["file"] != filename
            ]
        self._broadcast_status()

    def set_auto_phase(self, phase: int, enabled: bool):
        """Enable or disable auto-run for Phase 1 or Phase 2. Saves to config."""
        from .api.settings_api import _load_settings, _save_settings
        if phase == 1:
            self._auto_p1 = enabled
            key = "auto_p1"
        else:
            self._auto_p2 = enabled
            key = "auto_p2"
        saved = _load_settings()
        saved[key] = enabled
        _save_settings(saved)
        print(f"[capture] Auto P{phase} set to {enabled}")
        # When re-enabling P2, drain held items
        if phase == 2 and enabled:
            self._release_held_phase2()

    def _release_held_phase2(self):
        if not self._auto_p2 or self._recording:
            return
        with self._p2_active_lock:
            held = self._p2_held[:]
            self._p2_held.clear()
        for filepath, run_id in held:
            self._submit_phase2(filepath, run_id)

    def set_pause_processing_while_game_running(self, enabled: bool):
        """Backward-compatible mapping for older frontends."""
        return self.set_processing_guard_mode("game" if enabled else "off")

    def set_processing_guard_mode(self, mode: str):
        """Select when heavy analysis yields to Marathon."""
        if mode not in ("recording", "game", "off"):
            mode = "recording"
        self._processing_guard_mode = mode
        if self._processing_gate_active("p1"):
            self._release_ocr_model()
        self._notify_p1_workers()
        if not self._processing_gate_active():
            self._drain_p2_waiting()
        self._broadcast_status()
        return self.get_status()

    def _heavy_processing_blocked_by_game(self) -> bool:
        """Protect an already-running game before WGC delivers its first frame."""
        return self._processing_guard_mode == "game" and (
            self._recorder.window_name is not None or self._game_process_running
        )

    def _refresh_game_process_state(self):
        """Probe only from the watchdog, keeping status/settings requests nonblocking."""
        was_running = self._game_process_running
        if self._recorder.window_name is not None:
            self._game_process_running = True
        else:
            from .wasapi_loopback import find_process_id
            self._game_process_running = any(
                find_process_id(name) is not None for name in get_game_profile()["process_names"]
            )
        if self._game_process_running and not was_running and self._processing_guard_mode == "game":
            self._release_ocr_model()
        if not self._game_process_running:
            self._notify_p1_workers()

    def _notify_p1_workers(self):
        with self._p1_condition:
            self._p1_condition.notify_all()

    def _p1_checkpoint(self, filename, generation):
        self._worker_checkpoint(filename, generation, "p1")

    def _should_interrupt_work(self, filename, generation, phase):
        return (generation is not self._p1_generation or not self._running
                or filename in self._dismissed_files or self._processing_gate_active(phase))

    def _worker_checkpoint(self, filename, generation, phase, pause_key=None):
        paused = self._p2_paused if phase == "p2" else self._p1_paused
        pause_key = filename if pause_key is None else pause_key
        def cancelled():
            return (generation is not self._p1_generation or not self._running
                    or filename in self._dismissed_files)

        def check_cancelled():
            if cancelled():
                raise ProcessingCancelled(retry_on_restart=filename not in self._dismissed_files)

        with self._p1_condition:
            check_cancelled()
            if not self._processing_gate_active(phase):
                return
            paused.add(pause_key)
        try:
            # Publishing status can acquire other locks. Do it outside the
            # condition, then recheck the gate before sleeping to avoid a lost wake.
            if phase == "p1":
                self._release_ocr_model()
            self._broadcast_status()
            with self._p1_condition:
                self._p1_condition.wait_for(lambda: cancelled() or not self._processing_gate_active(phase))
                check_cancelled()
        finally:
            with self._p1_condition:
                paused.discard(pause_key)
            self._broadcast_status()

    def _processing_gate_active(self, phase: str = "p2") -> bool:
        """True when new work should be held to protect gameplay.

        Local (alpha) P1 is allowed in menus because it only does CPU work on
        captured screenshots. In claude mode P1 IS network — it uploads frames to
        the Claude API/CLI — so for an online shooter it must be held under the
        game-impact guard like P2, or a prior run's upload contends with the live
        match's ping. P2/media work (video scans, ffmpeg, clips) is always gated.
        """
        if self._processing_guard_mode == "off":
            return False
        if self._recording or self._starting_capture:
            return True
        return self._heavy_processing_blocked_by_game()

    def dismiss_item(self, filename: str):
        """Remove an item from the processing queue entirely without processing it."""
        # Mark for dispatcher to skip if still in _process_queue
        self._dismissed_files.add(filename)
        self._notify_p1_workers()
        # Remove from P2 waiting and held lists
        with self._p2_active_lock:
            self._p2_waiting = [(f, r) for f, r in self._p2_waiting if os.path.basename(f) != filename]
            self._p2_held = [(f, r) for f, r in self._p2_held if os.path.basename(f) != filename]
        # Write persistent .dismissed marker next to the recording
        run_tag = filename.replace(".stats.json", "").replace(".mp4", "")
        run_dir = os.path.join(self.clips_dir, run_tag)
        if os.path.isdir(run_dir):
            try:
                open(os.path.join(run_dir, filename + ".dismissed"), "w").close()
            except Exception:
                pass
            # Clean up marker files so the recording isn't re-queued
            for ext in ('.p1done', '.encoded', '.endgame', '.session', '.events', '.reprocess'):
                marker_path = os.path.join(run_dir, filename + ext)
                if os.path.exists(marker_path):
                    try:
                        os.remove(marker_path)
                    except Exception:
                        pass
        # Remove from UI
        self.remove_processing_item(filename)
        print(f"[capture] Dismissed: {filename}")

    def dismiss_all_failed(self):
        """Remove all error-status items from the processing queue."""
        with self._processing_lock:
            failed = [i["file"] for i in self._processing_items if i["status"] == "error"]
        for filename in failed:
            self.dismiss_item(filename)
        print(f"[capture] Dismissed {len(failed)} failed item(s)")

    def _required_work_pending_locked(self):
        """Whether an active or enabled queued job needs priority; caller owns _p2_active_lock."""
        return bool(self._p2_active or self._p1_processing
                or (self._auto_p1 and not self._process_queue.empty())
                or (self._auto_p2 and (self._p2_waiting or self._p2_held)))

    def _drain_full_previews(self):
        """Admit one optional full-recording preview when the required backlog is clear."""
        if not self._pending_full_previews or not self._running or self._processing_gate_active():
            return
        executor = self._p2_executor
        if executor is None:
            return
        with self._p2_active_lock:
            if self._required_work_pending_locked():
                return
            with self._asset_lock:
                if self._active_full_preview is not None or not self._pending_full_previews:
                    return
                # Only the dispatcher can account for a P1 future it submitted
                # before that future entered _p1_processing. Wake that owner
                # when a required job or the preceding preview frees the lane.
                if self._dispatcher_thread is not None and threading.current_thread() is not self._dispatcher_thread:
                    self._process_queue.activity.set()
                    return
                key = next(iter(self._pending_full_previews))
                generation, run = self._pending_full_previews.pop(key)
                self._active_full_preview = key

        def start_when_free():
            # A thumbnail can occupy the pool between admission and execution.
            # Keep the reservation but free this slot if required work arrived.
            with self._p2_active_lock:
                if self._required_work_pending_locked():
                    with self._asset_lock:
                        if self._running and generation is self._p1_generation:
                            self._pending_full_previews[key] = (generation, run)
                            self._active_full_preview = None
                            return
            run()

        try:
            executor.submit(start_when_free)
        except RuntimeError:
            with self._asset_lock:
                if self._active_full_preview == key:
                    self._active_full_preview = None
                    self._asset_generating.discard(key)

    def _run_asset_job(self, target, generate, *, background, queue_filename=None, full_preview=False,
                       replace_pending=False):
        """Deduplicate an asset task, schedule it, and cancel or park its own media child."""
        from .processing_control import controlled_work_active

        key = os.path.normcase(str(target))
        owner = queue_filename or key
        inline = controlled_work_active() and not background and not full_preview
        if inline:
            checkpoint()

        def independent_checkpoint():
            if manual and generation is self._p1_generation and not self._running:
                return
            self._worker_checkpoint(owner, generation, "p2", pause_key=key)

        def independent_interrupted():
            if manual and generation is self._p1_generation and not self._running:
                return False
            return self._should_interrupt_work(owner, generation, "p2")

        def release():
            with self._asset_lock:
                self._asset_generating.discard(key)
                if self._active_full_preview == key:
                    self._active_full_preview = None

        def run():
            try:
                if queue_filename is not None and (generation is not self._p1_generation
                        or not self._running or queue_filename in self._dismissed_files):
                    return
                if inline:
                    generate()
                else:
                    with processing_work(independent_checkpoint, independent_interrupted):
                        generate()
            except ProcessingCancelled:
                if inline:
                    raise
            except Exception as error:
                print(f"[assets] Generation failed for {target.name}: {error}")
            finally:
                release()
                if full_preview:
                    self._drain_full_previews()

        with self._asset_lock:
            generation = self._p1_generation
            manual = background and queue_filename is None and not self._running
            if key in self._asset_generating:
                # Run History can ask for the grid before the HUD scan supplies
                # its samples. Upgrade the waiting callback in its original slot.
                pending = self._pending_full_previews.get(key)
                if replace_pending and self._running and pending and pending[0] is generation:
                    self._pending_full_previews[key] = (generation, run)
                return
            executor = self._p2_executor
            if manual:
                # The library is still browsable with automatic capture stopped.
                if self._library_asset_executor is None:
                    self._library_asset_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="library-preview", initializer=perf.eco_qos_init,
                    )
                executor = self._library_asset_executor
            elif not inline and (not self._running or executor is None):
                return
            self._asset_generating.add(key)
            if full_preview and not manual:
                self._pending_full_previews[key] = (generation, run)
        if full_preview and not manual:
            self._drain_full_previews()
        elif inline:
            run()
        else:
            try:
                executor.submit(run)
            except RuntimeError:
                # Stop can shut down the pool between inspection and submit.
                release()

    def _generate_recording_assets(self, filepath: str, background: bool = False):
        """Generate missing full-run previews in the guarded media lane."""
        from pathlib import Path

        source = Path(filepath).absolute()
        from .review_samples import current_review_samples
        prepared = current_review_samples()
        if prepared and not prepared.ready:
            prepared = None

        def generate():
            checkpoint()
            if not source.is_file():
                return
            from .highlight_media import run_media, write_media
            thumb = source.with_name(source.stem + "_thumb.jpg")
            sprite = source.with_name(source.stem + "_sprite.jpg")
            need_thumb = not thumb.is_file() or thumb.stat().st_size <= 5000
            need_sprite = not (sprite.is_file() and sprite.stat().st_size > 5000 and sprite.with_suffix(".json").is_file())
            if need_thumb:
                endgame = source.parent / "screenshots" / "endgame.jpg"
                if endgame.is_file() and endgame.stat().st_size > 5000:
                    self._copy_endgame_thumbnail(endgame, thumb)
                    need_thumb = False
            if not (need_thumb or need_sprite):
                return

            probe = run_media(
                ['ffprobe', '-v', 'quiet', '-show_entries',
                 'format=duration', '-of', 'csv=p=0', str(source)],
                text=True, timeout=10,
            )
            duration = float(probe.stdout.strip()) if probe.stdout.strip() else 300
            if need_thumb:
                write_media(
                    ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
                     '-threads', '1', '-filter_threads', '1', '-ss', str(duration * 0.5),
                     '-i', str(source), '-frames:v', '1', '-vf', 'scale=384:-1', '-q:v', '5', '-threads', '1'],
                    thumb, timeout=30,
                )
            if need_sprite:
                from .video_processor import _generate_sprite_sheet
                if prepared:
                    _generate_sprite_sheet(str(source), duration, prepared=prepared)
                else:
                    _generate_sprite_sheet(str(source), duration)

        def generate_prepared():
            try:
                generate()
            finally:
                prepared.close()

        self._run_asset_job(source, generate_prepared if prepared else generate, background=background,
                            full_preview=True, replace_pending=prepared is not None)

    def _auto_save_recording(self, filepath: str, run_id: int | None, review_path: str | None = None):
        """Finalize recording after Phase 2, generate missing assets, and clean markers."""
        filename = os.path.basename(filepath)

        if not os.path.exists(filepath):
            print(f"[auto-save] Recording not found: {filepath}")
            return

        # Optional library previews must not occupy this run's Phase 2 slot.
        self._generate_recording_assets(review_path or filepath)

        # Clean up marker files
        for ext in ('.p1done', '.encoded', '.session'):
            marker = filepath + ext
            if os.path.exists(marker):
                os.remove(marker)

        print(f"[auto-save] Finalized: {filepath}")

    def _resolve_filepath(self, filename: str) -> str:
        """Resolve a recording filename to its full path in clips."""
        run_tag = filename.replace(".stats.json", "").replace(".mp4", "")
        return os.path.join(self.clips_dir, run_tag, filename)

    def reset_processing_item(self, filename: str):
        """Reset a failed processing item to queued and re-queue it."""
        filepath = self._resolve_filepath(filename)
        with self._processing_lock:
            for item in self._processing_items:
                if item["file"] == filename:
                    item["status"] = "queued"
                    item["run_id"] = None
                    item.pop("p1_failed", None)
                    break
        # Re-add to processing queue
        if os.path.exists(filepath):
            self._process_queue.put(filepath)
            print(f"[capture] Re-queued for processing: {filename}")

    def retry_processing(self, filename: str):
        """Retry a failed processing item. Resumes from where it left off."""
        filepath = self._resolve_filepath(filename)
        key = os.path.normcase(os.path.abspath(filepath))
        with self._p2_active_lock:
            if key in self._p1_processing or any(source == key for source, _ in self._p2_processing):
                return False
        if os.path.exists(filepath + ".reprocess"):
            self._update_processing_item(filepath, "queued")
            self._process_queue.put(filepath)
            return True
        run_id = None
        has_p1 = os.path.exists(filepath + ".p1done")

        with self._processing_lock:
            for item in self._processing_items:
                if item["file"] == filename:
                    run_id = item.get("run_id")
                    break

        if has_p1 and run_id and self._p2_executor:
            # Phase 1 done — retry just Phase 2 (gated by P2 worker limit)
            self._submit_phase2(filepath, run_id)
            print(f"[capture] Retrying Phase 2 for run #{run_id}: {filename}")
            return True
        elif os.path.exists(filepath):
            # Full retry from Phase 1
            self._update_processing_item(filepath, "queued")
            self._process_queue.put(filepath)
            print(f"[capture] Retrying from Phase 1: {filename}")
            return True
        return False

    def queue_reprocess(self, capture_source: str, run_id: int):
        """Persist an explicit stats re-read, including captures whose video was removed."""
        if not self._running:
            raise ValueError("Start detection before reprocessing saved evidence")
        from pathlib import Path
        source = Path(capture_source).resolve()
        if not source.is_relative_to(Path(self.clips_dir).resolve()):
            raise ValueError("Capture evidence is outside the active storage folder")
        screenshots = source.parent / "screenshots"
        if not screenshots.is_dir() or not any(path.suffix.lower() in (".jpg", ".png", ".webp") for path in screenshots.iterdir()):
            raise ValueError("No saved screenshots are available for this run")
        with self._processing_lock:
            if any(item["file"] == source.name for item in self._processing_items):
                raise ValueError("This capture is already queued for processing")
        with self._p2_active_lock:
            if os.path.normcase(str(source)) in self._p1_processing:
                raise ValueError("The previous read is still finishing")
            if any(reserved == os.path.normcase(str(source)) for reserved, _ in self._p2_processing):
                raise ValueError("The previous highlight job is still finishing")
        self._write_manifest(str(source) + ".reprocess", {"run_id": run_id})
        # Explicitly requesting a new read supersedes an old dismissal.
        Path(str(source) + ".dismissed").unlink(missing_ok=True)
        self._dismissed_files.discard(source.name)
        self._add_processing_item(str(source), 0, skip_thumbnail=True)
        self._process_queue.put(str(source))
        self._broadcast_status()

    # -- Processing (dispatcher + workers) -----------------------------

    def _dispatcher_loop(self, p1_workers: int):
        # Keep the backlog visible in the application queue. The executor's
        # internal queue cannot react to a match starting or auto-P1 pausing.
        active = set()
        generation = self._p1_generation
        while self._running and generation is self._p1_generation:
            # Clear before inspecting either queue so concurrent submissions
            # stay visible through their path/reservation or their wake signal.
            self._process_queue.activity.clear()
            if not any(not future.done() for future in active):
                self._drain_full_previews()
            if len(active) >= p1_workers:
                _, active = wait(active, timeout=1, return_when=FIRST_COMPLETED)
                self._drain_p2_waiting()
                continue
            if not self._auto_p1 or self._processing_gate_active("p1"):
                self._drain_p2_waiting()
                time.sleep(1)
                continue
            try:
                filepath = self._process_queue.get_nowait()
            except queue.Empty:
                self._drain_p2_waiting()
                self._process_queue.activity.wait(1.0)
                continue
            filename = os.path.basename(filepath)
            # Skip dismissed items
            if filename in self._dismissed_files:
                self._process_queue.task_done()
                continue
            try:
                active.add(self._p1_executor.submit(self._run_queued_phase1, filepath, generation))
            except RuntimeError:
                self._process_queue.put(filepath)
                if self._running:
                    raise
            finally:
                self._process_queue.task_done()
        print("[dispatcher] Stopped.")

    def _run_queued_phase1(self, filepath: str, generation=None):
        # Capture can start while get() waits for a file or before the pool
        # starts its worker. Check after both boundaries.
        if generation is None:
            generation = self._p1_generation
        filename = os.path.basename(filepath)
        if filename in self._dismissed_files:
            return
        if generation is not self._p1_generation or not self._running or not self._auto_p1 or self._processing_gate_active("p1"):
            self._process_queue.put(filepath)
            return
        try:
            with phase1_work(lambda: self._p1_checkpoint(filename, generation),
                             lambda: self._should_interrupt_work(filename, generation, "p1")):
                self._process_phase1(filepath)
        except Phase1Cancelled as cancelled:
            # A gameplay pause retains this worker. Shutdown unwinds it and
            # leaves the capture available to this engine or recovery on disk.
            if cancelled.retry_on_restart and filename not in self._dismissed_files:
                self._update_processing_item(filepath, "queued", detail="Waiting for capture engine to restart")
                self._process_queue.put(filepath)

    def _process_phase1(self, filepath: str):
        """Phase 1: stats extraction. Runs in P1 pool."""
        key = os.path.normcase(os.path.abspath(filepath))
        with self._p2_active_lock:
            if os.path.basename(filepath) in self._dismissed_files or key in self._p1_processing:
                return
            self._p1_processing.add(key)
        try:
            return self._process_phase1_inner(filepath)
        finally:
            with self._p2_active_lock:
                self._p1_processing.discard(key)
                if not self._p1_processing and (self._process_queue.empty() or not self._auto_p1):
                    self._release_ocr_model()
            if self._p1_executor is not None and self._p1_executor is self._p2_executor:
                self._drain_p2_waiting()

    def _process_phase1_inner(self, filepath: str):
        from .video_processor import process_recording, process_stats_capture, process_saved_evidence

        def on_phase(phase, detail=None):
            self._update_processing_item(filepath, phase, detail=detail)

        print(f"[p1] Processing: {filepath}")

        reprocess_marker = filepath + ".reprocess"
        if filepath.endswith(".stats.json") or os.path.exists(reprocess_marker):
            try:
                if os.path.exists(reprocess_marker):
                    with open(reprocess_marker, encoding="utf-8") as stream:
                        requested_run_id = int(json.load(stream)["run_id"])
                    result = process_saved_evidence(filepath, requested_run_id, on_phase=on_phase)
                    os.remove(reprocess_marker)
                else:
                    result = process_stats_capture(filepath, on_phase=on_phase)
                if filepath.endswith(".stats.json"):
                    with open(filepath, encoding="utf-8") as stream:
                        metadata = json.load(stream)
                    metadata["run_id"] = result["run_id"]
                    self._write_manifest(filepath, metadata)
                with self._processing_lock:
                    self._last_process_result = result
                self.remove_processing_item(os.path.basename(filepath))
            except Exception as error:
                if self._recording and self._processing_gate_active("p1"):
                    self._update_processing_item(filepath, "queued", detail="Paused while recording is active")
                    self._process_queue.put(filepath)
                else:
                    self._update_processing_item(filepath, "error", detail=str(error), p1_failed=True)
            self._broadcast_status()
            return

        # Check if Phase 1 was already completed in a previous session
        p1_marker = filepath + ".p1done"
        if os.path.exists(p1_marker):
            try:
                run_id = int(open(p1_marker).read().strip())
                print(f"[p1] Already done (run #{run_id}), submitting to Phase 2...")
                self._submit_phase2(filepath, run_id)
                return
            except Exception as e:
                print(f"[p1] Resume failed: {e}, starting fresh")
                os.remove(p1_marker)

        try:
            result = process_recording(filepath, self.clips_dir, on_phase=on_phase)
            with self._processing_lock:
                self._last_process_result = result
            if result["status"] != "success":
                if self._recording:
                    print(f"[p1] Aborted for match — re-queuing {os.path.basename(filepath)}")
                    self._update_processing_item(
                        filepath, "queued", detail="Paused while recording is active",
                    )
                    self._process_queue.put(filepath)
                    return
                self._update_processing_item(filepath, "error")
                print(f"[p1] Failed: {result}")
                return

            run_id = result["run_id"]

            # Store P1 detection flags on the processing item
            analysis = result.get("analysis", {})
            filename = os.path.basename(filepath)
            with self._processing_lock:
                for item in self._processing_items:
                    if item["file"] == filename:
                        item["loading_screen_found"] = analysis.get("loading_screen_found", False)
                        item["stats_tab_found"] = analysis.get("stats_tab_found", False)
                        item["loadout_tab_found"] = analysis.get("loadout_tab_found", False)
                        break

            self._update_processing_item(filepath, "phase1_done", run_id=run_id)
            try:
                with open(filepath + ".p1done", "w") as f:
                    f.write(str(run_id))
            except Exception as e:
                print(f"[p1] Failed to write .p1done marker: {e}")

            # Update recording_path in DB (already in clips folder)
            if run_id:
                try:
                    from .database import SessionLocal
                    from .models import Run
                    db = SessionLocal()
                    run = db.query(Run).filter(Run.id == run_id).first()
                    if run and (not run.recording_path or not os.path.exists(run.recording_path)):
                        run.recording_path = filepath
                        db.commit()
                    db.close()
                except Exception as e:
                    print(f"[p1] DB recording_path update failed: {e}")

            # P1 can run in menus, so keep it light. Heavy assets are generated
            # after Phase 2 when the heavy media gate allows it.
            try:
                self._generate_thumbnail(filepath, 0)
            except Exception:
                pass

            # Invalidate clips cache so the new recording shows up immediately
            from .api.capture_api import invalidate_clips_cache
            invalidate_clips_cache()

            # Submit Phase 2 (gated by worker limit)
            self._submit_phase2(filepath, run_id)

        except Exception as e:
            if self._recording:
                print(f"[p1] Aborted for match — re-queuing {os.path.basename(filepath)}")
                self._update_processing_item(
                    filepath, "queued", detail="Paused while recording is active",
                )
                self._process_queue.put(filepath)
                return
            self._update_processing_item(filepath, "error")
            print(f"[p1] Error: {e}")

    @staticmethod
    def _completed_phase2(filepath: str, run) -> bool:
        if run is None or not run.grade or not run.summary:
            return False
        marker = filepath + ".p2done"
        try:
            if not os.path.isfile(marker) or os.path.getsize(marker) > 8192:
                return False
            with open(marker, encoding="utf-8") as stream:
                completed = json.load(stream)
            if not isinstance(completed, dict):
                return False
            review = os.path.abspath(completed.get("recording_path") or filepath)
            if (completed.get("run_id") != run.id or not os.path.isfile(review)
                    or os.path.normcase(os.path.dirname(review)) != os.path.normcase(os.path.dirname(os.path.abspath(filepath)))):
                return False
            from .video_processor import _phase2_stats_fingerprint
            return not completed.get("stats_fingerprint") or completed["stats_fingerprint"] == _phase2_stats_fingerprint(run)
        except (OSError, ValueError, TypeError, KeyError):
            return False

    def _scorecards_first_locked(self) -> bool:
        """Give a LOW-mode backlog of scorecards first use of the shared worker."""
        return (self._p1_executor is not None and self._p1_executor is self._p2_executor
                and (bool(self._p1_processing) or (self._auto_p1 and not self._process_queue.empty())))

    def _submit_phase2(self, filepath: str, run_id: int):
        """Queue a canonical capture once across running, waiting and held work."""
        generation = self._p1_generation
        filepath = os.path.abspath(filepath)
        key = (os.path.normcase(filepath), run_id)
        from .database import SessionLocal
        from .models import Run
        with SessionLocal() as db:
            completed_run = db.get(Run, run_id)
            if self._completed_phase2(filepath, completed_run):
                self.remove_processing_item(os.path.basename(filepath))
                return
        from .recording_media import sidecar_audio_path
        waiting_audio = os.path.exists(sidecar_audio_path(filepath) + ".recording")
        submit = False
        with self._p2_active_lock:
            if os.path.basename(filepath) in self._dismissed_files:
                return
            if not hasattr(self, "_p2_processing"):
                self._p2_processing = set()
                self._p2_retry_after = {}
            if any(source == key[0] or identifier == run_id for source, identifier in self._p2_processing):
                return
            queued = self._p2_waiting + self._p2_held
            if any(os.path.normcase(os.path.abspath(source)) == key[0] or identifier == run_id
                   for source, identifier in queued):
                return
            if not self._auto_p2 or self._recording:
                self._p2_held.append((filepath, run_id))
                status = "phase1_done"
            elif (waiting_audio or self._processing_gate_active("p2") or
                  self._p2_active >= self._p2_max_workers or self._scorecards_first_locked()):
                self._p2_waiting.append((filepath, run_id))
                if waiting_audio:
                    self._p2_retry_after[key] = time.monotonic() + 1.0
                status = "phase1_done" if waiting_audio else "queued"
            else:
                self._p2_active += 1
                self._p2_processing.add(key)
                status = "analyzing_gameplay"
                submit = True
        self._update_processing_item(filepath, status, run_id=run_id,
                                     detail="Waiting for game audio to finish saving" if waiting_audio else None)
        if submit:
            try:
                self._p2_executor.submit(self._process_phase2, filepath, run_id, generation)
            except Exception as error:
                self._update_processing_item(filepath, "error", run_id=run_id, detail=str(error))
                self._p2_finished(filepath, run_id)

    def _drain_p2_waiting(self):
        """Submit waiting Phase 2 jobs when the game-impact gate is clear."""
        generation = self._p1_generation
        if not self._running or self._processing_gate_active("p2") or not self._auto_p2 or not self._p2_executor:
            return
        from .recording_media import sidecar_audio_path
        ready = []
        with self._p2_active_lock:
            if self._scorecards_first_locked():
                return
            if not hasattr(self, "_p2_processing"):
                self._p2_processing = set()
                self._p2_retry_after = {}
            remaining = []
            seen_paths, seen_runs = set(), set()
            now = time.monotonic()
            for filepath, run_id in self._p2_waiting:
                key = (os.path.normcase(os.path.abspath(filepath)), run_id)
                if key[0] in seen_paths or run_id in seen_runs:
                    continue
                seen_paths.add(key[0])
                seen_runs.add(run_id)
                if any(source == key[0] or identifier == run_id for source, identifier in self._p2_processing):
                    continue
                if os.path.exists(sidecar_audio_path(filepath) + ".recording"):
                    self._p2_retry_after[key] = now + 1.0
                if (self._p2_retry_after.get(key, 0) > now or
                        self._p2_active >= self._p2_max_workers):
                    remaining.append((filepath, run_id))
                    continue
                self._p2_retry_after.pop(key, None)
                self._p2_active += 1
                self._p2_processing.add(key)
                ready.append((filepath, run_id))
            self._p2_waiting = remaining
        for filepath, run_id in ready:
            self._update_processing_item(filepath, "analyzing_gameplay", run_id=run_id)
            try:
                self._p2_executor.submit(self._process_phase2, filepath, run_id, generation)
            except Exception as error:
                self._update_processing_item(filepath, "error", run_id=run_id, detail=str(error))
                self._p2_finished(filepath, run_id)

    def _p2_finished(self, filepath: str, run_id: int, retry_delay=None):
        """Called when a P2 job completes. Drains waiting list if slots available."""
        key = (os.path.normcase(os.path.abspath(filepath)), run_id)
        with self._p2_active_lock:
            self._p2_active = max(0, self._p2_active - 1)
            self._p2_processing.discard(key)
            # Release the reservation and transfer it back to the queue atomically.
            if retry_delay is not None and os.path.basename(filepath) not in self._dismissed_files:
                self._p2_retry_after[key] = time.monotonic() + retry_delay
                if (filepath, run_id) not in self._p2_waiting:
                    self._p2_waiting.append((filepath, run_id))
        if self._running:
            self._drain_p2_waiting()
            self._drain_full_previews()

    def _process_phase2(self, filepath: str, run_id: int, generation=None):
        from .review_samples import collecting_review_samples
        filename = os.path.basename(filepath)
        retry_delay = None
        if generation is None:
            generation = self._p1_generation
        try:
            with collecting_review_samples(), processing_work(lambda: self._worker_checkpoint(filename, generation, "p2"),
                                 lambda: self._should_interrupt_work(filename, generation, "p2")):
                checkpoint()
                retry_delay = self._run_phase2(filepath, run_id)
        except ProcessingCancelled as stopped:
            if stopped.retry_on_restart and filename not in self._dismissed_files:
                retry_delay = 0
                self._update_processing_item(filepath, "phase1_done", run_id=run_id)
        finally:
            self._p2_finished(filepath, run_id, retry_delay)

    def _run_phase2(self, filepath: str, run_id: int):
        """Phase 2: video narrative + clip cutting. Runs in P2 pool.

        On success: auto-save → remove from queue (item vanishes).
        On failure: set error status → RETRY available.
        """
        from .video_processor import process_recording_phase2

        def on_phase(phase, detail=None):
            self._update_processing_item(filepath, phase, detail=detail)

        try:
            print(f"[p2] Starting Phase 2 for run #{run_id}...")
            p2_result = process_recording_phase2(
                filepath, self.clips_dir, run_id, on_phase=on_phase
            )

            # Check if narrative actually made it to the DB
            p2_success = False
            if p2_result and p2_result.get("status") == "success":
                p2_success = True

            if p2_success:
                print(f"[p2] Done: run #{run_id}, {len(p2_result.get('clips', []) if p2_result else [])} clips")
                # Auto-save: move recording, generate assets, clean up markers
                self._auto_save_recording(filepath, run_id, review_path=p2_result.get("recording_path"))
                # Remove from processing queue — item vanishes
                self.remove_processing_item(os.path.basename(filepath))
            elif p2_result and p2_result.get("status") in ("awaiting_audio", "stats_changed"):
                self._update_processing_item(filepath, "phase1_done", run_id=run_id,
                                             detail=p2_result.get("error") or "Waiting for game audio to finish saving")
                return 1
            elif self._recording:
                # An external analyzer can abort its upload when recording starts.
                print(f"[p2] Aborted for match — re-holding run #{run_id}")
                self._update_processing_item(filepath, "phase1_done", run_id=run_id)
                return 1
            else:
                print(f"[p2] Failed: {p2_result}")
                self._update_processing_item(filepath, "error", run_id=run_id, p2_failed=True)
                try:
                    log_path = os.path.join(self.clips_dir, "phase2_errors.log")
                    with open(log_path, "a") as f:
                        f.write(f"\n--- {datetime.now().isoformat()} | run #{run_id} | {os.path.basename(filepath)} ---\n")
                        f.write(f"Result: {p2_result}\n")
                except Exception:
                    pass

        except Exception as e:
            if self._recording:
                print(f"[p2] Aborted for match — re-holding run #{run_id}")
                self._update_processing_item(filepath, "phase1_done", run_id=run_id)
                return 1
            else:
                self._update_processing_item(filepath, "error", run_id=run_id)
                print(f"[p2] Error: {e}")

    # -- Resume + helpers ----------------------------------------------

    def _resume_unprocessed(self):
        """Scan clips directory for unprocessed run recordings."""
        try:
            from pathlib import Path
            from .recording_media import reconcile_audio_marker, sidecar_audio_path

            clips_root = Path(self.clips_dir).resolve()
            audio_recoveries = {}
            # A stopped engine retains its queue. Its dispatcher may already
            # be draining it while this startup scan reads on-disk requests.
            with self._p2_active_lock:
                pending_sources = set(self._p1_processing)
            with self._processing_lock:
                row_status = {os.path.normcase(os.path.abspath(item["path"])): item["status"]
                              for item in self._processing_items if item.get("path")}
            pending_sources.update(source for source, status in row_status.items()
                                   if status in ("queued", "extracting_frames", "analyzing_stats", "saving"))

            def active_audio_paths():
                audio = getattr(self, "_audio", None)
                owner_lock = getattr(audio, "_lock", None)
                if owner_lock is None:
                    return None  # Current-process ownership cannot be attested.
                try:
                    with owner_lock:
                        writer = getattr(audio, "_thread", None)
                        if writer is not None and writer.is_alive():
                            path = getattr(getattr(audio, "status", None), "path", None)
                            return {os.fspath(path)} if isinstance(path, (str, os.PathLike)) else None
                        return set()
                except Exception:
                    return None

            def add_resumed_item(source, duration, skip_thumbnail=False):
                key = os.path.normcase(os.path.abspath(source))
                if row_status.get(key) in ("error", "phase1_failed"):
                    self._update_processing_item(source, "queued", p1_failed=False)
                else:
                    self._add_processing_item(source, duration, skip_thumbnail=skip_thumbnail)
                recovery = audio_recoveries.get(os.path.dirname(source))
                if recovery:
                    with self._processing_lock:
                        for item in self._processing_items:
                            if item["file"] == os.path.basename(source):
                                item["audio_recovery"] = dict(recovery)
                                item["capture_warning"] = recovery["warning"]
                                item.setdefault("detail", recovery["warning"])
                                break

            def add_resumed_video(source):
                if self._processing_gate_active():
                    # Duration/thumbnail are optional queue metadata. The media
                    # workers can read the recording when gameplay ends.
                    add_resumed_item(source, None, skip_thumbnail=True)
                else:
                    from .video_processor import _get_video_duration
                    add_resumed_item(source, _get_video_duration(source))

            # Scan clips/run_*/run_*.mp4 for recordings
            mp4_files = []
            for entry in os.listdir(self.clips_dir):
                if not entry.startswith("run_"):
                    continue
                run_dir = os.path.join(self.clips_dir, entry)
                if not os.path.isdir(run_dir):
                    continue
                owned_dir = Path(run_dir).resolve()
                if owned_dir == clips_root or not owned_dir.is_relative_to(clips_root):
                    continue
                canonical = os.path.join(run_dir, entry + ".mp4")
                audio = sidecar_audio_path(canonical)
                evidence = canonical + ".audio-recovery.json"
                if os.path.isfile(audio + ".recording"):
                    # Reconcile before the stats/reprocess/completion branches:
                    # a crashed writer can outlive its original MP4 or queue row.
                    owned_paths = [canonical, audio, audio + ".recording", evidence, evidence + ".tmp"]
                    for suffix in (".timing.json", ".recovery.json"):
                        owned_paths.extend((audio + suffix, audio + suffix + ".tmp"))
                    if all(Path(path).resolve().parent == owned_dir for path in owned_paths):
                        recovery = reconcile_audio_marker(canonical, active_audio_paths=active_audio_paths())
                        if recovery.get("status") != "absent":
                            messages = {
                                "active": "Audio writer is still active; waiting for it to finish saving",
                                "unknown_owner": "Audio writer ownership could not be verified; original audio retained",
                                "unavailable": "Audio recovery is unavailable; original audio retained",
                                "recovered": "Game audio was recovered after an interrupted recording",
                                "audio_off": "Capture ended before any audio samples were saved",
                            }
                            recovery = dict(recovery)
                            recovery.update(schema_version=1, warning=recovery.get("warning") or
                                            messages.get(recovery.get("status"), "Original audio retained"))
                            audio_recoveries[run_dir] = recovery
                            try:
                                self._write_manifest(evidence, recovery)
                            except OSError as error:
                                print(f"[resume] Audio recovery warning could not be saved: {error}")
                    else:
                        audio_recoveries[run_dir] = {
                            "status": "unavailable", "schema_version": 1,
                            "warning": "Audio recovery paths leave their capture folder; original files retained",
                        }
                    if run_dir in audio_recoveries:
                        print(f"[resume] {entry}: {audio_recoveries[run_dir]['warning']}")
                elif (Path(evidence).resolve().parent == owned_dir and os.path.isfile(evidence)
                      and os.path.getsize(evidence) <= 65536):
                    try:
                        with open(evidence, encoding="utf-8") as stream:
                            previous_recovery = json.load(stream)
                        if (isinstance(previous_recovery, dict) and
                                previous_recovery.get("status") in ("recovered", "audio_off") and
                                isinstance(previous_recovery.get("warning"), str)):
                            audio_recoveries[run_dir] = previous_recovery
                    except (OSError, ValueError):
                        pass
                pending_reprocess = [name for name in os.listdir(run_dir) if name.endswith(".reprocess")]
                if pending_reprocess:
                    for marker_name in pending_reprocess:
                        source = os.path.join(run_dir, marker_name.removesuffix(".reprocess"))
                        if os.path.normcase(os.path.abspath(source)) in pending_sources:
                            continue
                        add_resumed_item(source, 0, skip_thumbnail=True)
                        self._process_queue.put(source)
                        self.resumed_count += 1
                    continue
                stats_manifest = os.path.join(run_dir, entry + ".stats.json")
                if os.path.exists(stats_manifest) and not os.path.exists(stats_manifest + ".dismissed"):
                    if os.path.normcase(os.path.abspath(stats_manifest)) in pending_sources:
                        continue
                    try:
                        with open(stats_manifest, encoding="utf-8") as stream:
                            metadata = json.load(stream)
                        changed = False
                        recovery = audio_recoveries.get(run_dir)
                        if recovery:
                            metadata["audio_recovery"] = dict(recovery)
                            previous = metadata.get("capture_warning")
                            if isinstance(previous, str) and previous and recovery["warning"] not in previous:
                                metadata["capture_warning"] = previous + "; " + recovery["warning"]
                            elif not previous:
                                metadata["capture_warning"] = recovery["warning"]
                            changed = True
                        if not metadata.get("run_id"):
                            if metadata.get("state") == "capturing":
                                metadata.update(state="complete", interrupted=True)
                                changed = True
                            if changed:
                                self._write_manifest(stats_manifest, metadata)
                            add_resumed_item(stats_manifest, metadata.get("duration_seconds", 0), skip_thumbnail=True)
                            self._process_queue.put(stats_manifest)
                            self.resumed_count += 1
                        elif changed:
                            self._write_manifest(stats_manifest, metadata)
                    except (OSError, ValueError) as error:
                        print(f"[resume] Screenshot capture could not be resumed: {error}")
                    continue
                mp4 = os.path.join(run_dir, entry + ".mp4")
                if os.path.exists(mp4):
                    mp4_files.append((entry + ".mp4", mp4))

            if not mp4_files:
                return

            existing_files = set()
            with self._processing_lock:
                existing_files = {item["file"] for item in self._processing_items}

            resumed = 0
            for filename, filepath in sorted(mp4_files):
                if filename in existing_files:
                    continue

                # Skip permanently dismissed recordings
                if (
                    os.path.exists(filepath + ".dismissed")
                    or os.path.exists(filepath + ".capture_failed")
                ):
                    continue

                file_size = os.path.getsize(filepath)
                if file_size < 1024 * 1024:
                    continue

                # Check if this run is *fully* processed (Phase 2 summary written).
                # Note: Phase 1 also writes a Run row (with stats) but leaves summary
                # NULL — those need to fall through to the .p1done resume branch so
                # Phase 2 picks them up. Only skip when summary is present.
                try:
                    from .database import SessionLocal
                    from .models import Run
                    db = SessionLocal()
                    existing_run = db.query(Run).filter((Run.recording_path == filepath) | (Run.capture_source == filepath)).first()
                    if existing_run is None:
                        # Also check by date match (older runs may have a different recording_path)
                        run_tag = filename.replace(".mp4", "")  # run_YYYYMMDD_HHMMSS
                        ts_str = run_tag.replace("run_", "")    # YYYYMMDD_HHMMSS
                        try:
                            from datetime import datetime
                            run_date = datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
                            existing_run = db.query(Run).filter(Run.date == run_date).first()
                        except Exception:
                            pass
                    db.close()
                    if existing_run is not None and (
                        self._completed_phase2(filepath, existing_run)
                        # Legacy completed/manual reports predate the P2 marker
                        # protocol and may retain a stale P1 marker after cleanup.
                        or (existing_run.profile_version is None and bool(existing_run.summary))
                    ):
                        continue  # Fully processed — skip
                except Exception:
                    pass

                # Check marker files for previous progress
                p1_marker = filepath + ".p1done"

                if os.path.exists(p1_marker):
                    try:
                        with open(p1_marker, encoding="utf-8-sig") as stream:
                            run_id = int(stream.read().strip())
                    except Exception:
                        run_id = None

                    # Check DB: is this run fully processed (has summary)?
                    fully_done = False
                    legacy_done = False
                    if run_id:
                        try:
                            from .database import SessionLocal
                            from .models import Run
                            db = SessionLocal()
                            run = db.query(Run).filter(Run.id == run_id).first()
                            legacy_done = (run is not None and run.profile_version is None and bool(run.summary))
                            fully_done = not legacy_done and self._completed_phase2(filepath, run)
                            db.close()
                        except Exception:
                            pass

                    if legacy_done:
                        # An old marker can be the only surviving link to this
                        # saved report. Retain its existing media linkage as-is.
                        continue
                    if fully_done:
                        # Fully processed — just auto-save and we're done
                        print(f"[resume] Run #{run_id} fully processed — auto-saving")
                        self._auto_save_recording(filepath, run_id)
                        # Don't add to queue — it's done
                    else:
                        # Phase 1 done, phase 2 needed
                        add_resumed_video(filepath)
                        self._submit_phase2(filepath, run_id)
                        print(f"[resume] Run #{run_id} — resuming Phase 2")
                    resumed += 1
                    continue

                add_resumed_video(filepath)
                self._process_queue.put(filepath)
                resumed += 1

            if resumed:
                self.resumed_count = resumed
                print(f"[capture] Auto-resumed {resumed} unprocessed recording(s)")

        except Exception as e:
            print(f"[capture] Resume scan failed: {e}")
