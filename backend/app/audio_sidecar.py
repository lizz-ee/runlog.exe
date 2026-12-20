"""Record game audio with an owned writer and capture-clock metadata."""

from __future__ import annotations

import json
import os
import threading
import time
import wave
from dataclasses import asdict, dataclass

import numpy as np


@dataclass
class AudioSidecarStatus:
    active: bool = False
    path: str | None = None
    error: str | None = None
    capture_scope: str = "off"
    first_sample_at: float | None = None
    video_started_at: float | None = None
    timestamp_source: str | None = None
    frames_written: int = 0
    discontinuities: int = 0
    timestamp_errors: int = 0


class AudioSidecarRecorder:
    """Record a process tree, with explicit opt-in for system-loopback fallback."""

    def __init__(self, sample_rate: int = 48000, channels: int = 2,
                 chunk_seconds: float = 0.5, target_image: str = "Marathon.exe",
                 allow_system_fallback: bool = False):
        self.sample_rate = sample_rate
        self.channels = channels
        self.chunk_frames = max(1024, int(sample_rate * chunk_seconds))
        self.target_image = target_image
        self.allow_system_fallback = allow_system_fallback
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.status = AudioSidecarStatus()
        self._timing_checkpointed = False

    @property
    def active(self) -> bool:
        return self.status.active

    @property
    def path(self) -> str | None:
        return self.status.path

    @property
    def error(self) -> str | None:
        return self.status.error

    def start(self, wav_path: str, video_started_at: float | None = None) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self.status.active and not self._stop.is_set() and self.status.path == wav_path:
                    return True
                self.status.error = "Previous audio capture still owns its writer"
                return False
            self._stop = threading.Event()
            os.makedirs(os.path.dirname(os.path.abspath(wav_path)), exist_ok=True)
            self.status = AudioSidecarStatus(active=True, path=wav_path, video_started_at=video_started_at)
            self._timing_checkpointed = False
            from .recording_media import audio_writer_marker
            ownership = audio_writer_marker(video_started_at=video_started_at, sample_rate=self.sample_rate,
                                           channels=self.channels,
                                           capture_scope="unknown" if self.allow_system_fallback else "process")
            try:
                marker_text = json.dumps(ownership, allow_nan=False)
                with open(wav_path + ".recording", "x", encoding="utf-8") as marker:
                    marker.write(marker_text)
            except (OSError, ValueError, TypeError) as error:
                self.status.active = False
                self.status.error = f"Could not acquire audio writer ownership: {error}"
                return False
            self._thread = threading.Thread(target=self._record_loop, args=(wav_path, ownership["writer_token"]),
                                            daemon=True, name="audio-sidecar")
            try:
                self._thread.start()
            except RuntimeError as error:
                self._thread = None
                self.status.active = False
                self.status.error = f"Could not start audio writer: {error}"
                self._release_marker(wav_path, ownership["writer_token"])
                return False
            return True

    def stop(self, timeout: float = 2.0) -> str | None:
        with self._lock:
            thread = self._thread
            path = self.status.path
            self._stop.set()
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            if thread and thread.is_alive():
                self.status.error = "Audio capture did not stop before the timeout"
                return None
            self.status.active = False
            if self._thread is thread:
                self._thread = None
        if path and os.path.isfile(path) and os.path.getsize(path) > 44:
            return path
        return None

    @staticmethod
    def _release_marker(wav_path: str, writer_token: str) -> None:
        try:
            with open(wav_path + ".recording", encoding="utf-8") as marker:
                ownership = json.load(marker)
            if isinstance(ownership, dict) and ownership.get("writer_token") == writer_token:
                os.remove(wav_path + ".recording")
        except (OSError, ValueError):
            pass

    def _record_loop(self, wav_path: str, writer_token: str) -> None:
        try:
            if self._stop.is_set():
                return
            if self._try_process_loopback(wav_path):
                return
            if self.allow_system_fallback and not self._stop.is_set():
                self._record_loop_system(wav_path)
            elif not self._stop.is_set():
                self._fail(self.status.error or "Game-only audio capture is unavailable")
        except Exception as error:
            self._fail(f"audio capture failed: {error}")
        finally:
            with self._lock:
                self.status.active = False
                if self.status.error in ("Previous audio capture still owns its writer", "Audio capture did not stop before the timeout"):
                    self.status.error = None
            self._write_timing(wav_path)
            self._release_marker(wav_path, writer_token)

    def _observe_packet(self, frames: int, captured_at: float | None, flags: int = 0,
                        timestamp_source: str = "wasapi_qpc") -> None:
        checkpoint_path = None
        with self._lock:
            if self.status.first_sample_at is None and captured_at is not None:
                self.status.first_sample_at = captured_at - self.status.frames_written / self.sample_rate
                self.status.timestamp_source = timestamp_source
            self.status.frames_written += frames
            self.status.discontinuities += int(bool(flags & 1))
            self.status.timestamp_errors += int(bool(flags & 4))
            if self.status.first_sample_at is not None and self.status.path and not self._timing_checkpointed:
                self._timing_checkpointed = True
                checkpoint_path = self.status.path
        if checkpoint_path:
            # One atomic checkpoint per capture preserves the first QPC if the
            # backend exits before the writer can publish its final WAV timing.
            self._write_timing(checkpoint_path)

    def _write_timing(self, wav_path: str) -> None:
        with self._lock:
            metadata = asdict(self.status)
        metadata.update(schema_version=1, sample_rate=self.sample_rate, channels=self.channels,
                        stopped_at=time.monotonic(),
                        complete=self._stop.is_set() and not metadata["active"] and not metadata["error"])
        target = wav_path + ".timing.json"
        temporary = target + ".tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as output:
                json.dump(metadata, output, indent=2, allow_nan=False)
            os.replace(temporary, target)
        except (OSError, ValueError, TypeError) as error:
            print(f"[audio] Could not save capture timing: {error}")
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)

    def _try_process_loopback(self, wav_path: str) -> bool:
        try:
            from . import wasapi_loopback
            pid = wasapi_loopback.find_process_id(self.target_image)
            if not pid:
                self.status.error = f"{self.target_image} was not found for game-only audio"
                return False
            self.status.capture_scope = "process"
            wasapi_loopback.record_process_loopback(
                pid, wav_path, self._stop, self.sample_rate, self.channels,
                on_packet=self._observe_packet,
            )
            return True
        except Exception as error:
            if self._stop.is_set():
                self.status.error = None
                return True
            self.status.error = f"Process audio capture ended: {error}"
            if os.path.isfile(wav_path) and os.path.getsize(wav_path) > 44:
                print(f"[audio] {self.status.error}")
                return True
            self.status.capture_scope = "off"
            return False

    def _record_loop_system(self, wav_path: str) -> None:
        try:
            import soundcard as sc
            speaker = sc.default_speaker()
            if speaker is None:
                self._fail("No default speaker loopback device")
                return
            loopback = sc.get_microphone(id=str(speaker.name), include_loopback=True)
            self.status.capture_scope = "system"
            self.status.error = None
            with wave.open(wav_path, "wb") as wav:
                wav.setnchannels(self.channels)
                wav.setsampwidth(2)
                wav.setframerate(self.sample_rate)
                with loopback.recorder(samplerate=self.sample_rate, channels=self.channels) as recorder:
                    while not self._stop.is_set():
                        data = recorder.record(numframes=self.chunk_frames)
                        if data is None or len(data) == 0:
                            continue
                        wav.writeframesraw(self._float_to_pcm16(data))
                        self._observe_packet(len(data), time.monotonic() - len(data) / self.sample_rate,
                                             timestamp_source="monotonic_estimate")
        except Exception as error:
            self._fail(f"System audio capture failed: {error}")

    def _fail(self, message: str) -> None:
        with self._lock:
            self.status.active = False
            self.status.error = message
        print(f"[audio] {message}")

    @staticmethod
    def _float_to_pcm16(data) -> bytes:
        array = np.asarray(data, dtype=np.float32)
        if array.ndim == 1:
            array = array.reshape(-1, 1)
        array = np.nan_to_num(array, nan=0.0, posinf=1.0, neginf=-1.0)
        return (np.clip(array, -1.0, 1.0) * 32767.0).astype("<i2", copy=False).tobytes()
