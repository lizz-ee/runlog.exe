"""
HUD Detector — Read game HUD elements from video frames to detect highlights.

Crops the bottom-left HUD region (squad list, health bar, kill feed) and
uses template matching + OCR to identify events:
  - Kill feed: "RUNNER ELIM", "COMBATANT ELIM", "FINISHER"
  - Health bar: pixel color analysis (green → red = critical)
  - Squad status: "REVIVING...", "ELIMINATED"
  - Death screen: "NEURAL LINK SEVERED" (full-frame template)
  - Extraction: "MATTER TRANSFER IN" / "//RUN_COMPLETE" (full-frame template)
"""

import logging
import os
import subprocess
import threading
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from PIL import Image

from ..highlight_media import decode_options, run_media, sampling_info, video_playback_start
from ..processing_control import checkpoint, controlled_work_active, current_interrupt_guard, processing_work
from ..review_samples import current_review_samples
from .ocr_pipeline import _ocr_sync

logger = logging.getLogger(__name__)

# HUD crop region: bottom-left (squad + health + kill feed)
HUD_CROP = (0.0, 0.58, 0.57, 1.0)  # (x1%, y1%, x2%, y2%)

# Kill feed crop: center-bottom (RUNNER ELIM / COMBATANT ELIM text)
KILL_FEED_CROP = (0.35, 0.70, 0.57, 0.80)

# Health bar region (just the bar itself)
HEALTH_BAR_CROP = (0.02, 0.88, 0.25, 0.92)

# Event types
EVENT_PVP_KILL = "pvp_kill"
EVENT_PVE_KILL = "pve_kill"
EVENT_DEATH = "death"
EVENT_EXTRACTION = "extraction"
EVENT_CLOSE_CALL = "close_call"
EVENT_REVIVE = "revive"
EVENT_COMBAT = "combat"
EVENT_IDLE = "idle"
EVENT_LOADING = "loading"
EVENT_POSTGAME = "postgame"

# Seek on the original sampling clock. Only an unfinished minute needs decoding
# again if gameplay interrupts a normal, zero-start RunLog recording.
_BATCH_SECONDS = 60


def _can_batch_frames(path: str) -> bool:
    try:
        info = sampling_info(path)
        return (len(info["streams"]) == 1 and float(info["streams"][0]["start_time"]) == 0
                and float(info["format"]["start_time"]) == 0
                and float(info["format"]["duration"]) > _BATCH_SECONDS)
    except (ValueError, KeyError, TypeError, IndexError):
        return False


def _expected_sample_count(path, fps):
    # Container duration can include an audio tail. Only a zero-start video's
    # own clock can constrain its sample count. The fps filter defaults to
    # nearest rounding at EOF; use exact track ticks if the container has them.
    try:
        info = sampling_info(path)
        stream, = info["streams"]
        if float(stream["start_time"]) == 0 and float(info["format"]["start_time"]) == 0:
            if stream.get("duration_ts") not in (None, "N/A") and stream.get("time_base"):
                duration = int(stream["duration_ts"]) * Fraction(stream["time_base"])
            else:
                duration = Fraction(stream["duration"])
            return max(0, int(duration * Fraction(str(fps)) + Fraction(1, 2)))
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        pass
    return 0


class _ReadInterrupted(BaseException):
    """An in-flight read must yield to the thread responsible for reaping FFmpeg."""


_background_images = threading.local()


def _read_hud_image(path):
    reader = getattr(_background_images, "reader", None)
    if reader is None or reader.direct_decode is False:
        return cv2.imread(path)
    try:
        if reader.image_shape is None:
            with Image.open(path) as image:
                w, h = image.size
            if w * h > 16_000_000:
                reader.direct_decode = False
                return cv2.imread(path)
            reader.image_shape = (h, w, 3)
        # Let OpenCV decode into NumPy-owned memory instead of allocating a
        # second full-resolution BGR image for the Python binding's copy.
        # The local array is released when analyze_frame returns.
        return cv2.imread(path, np.empty(reader.image_shape, np.uint8), cv2.IMREAD_COLOR)
    except (OSError, ValueError, TypeError, cv2.error):
        reader.direct_decode = False
        return cv2.imread(path)


class _EarlyHUDReads:
    """Only validated batch paths can publish these tentative readings."""

    def __init__(self, analyze, interrupt):
        self.analyze = analyze
        self.interrupt = interrupt
        self.results = {}
        self.stop = threading.Event()
        self.worker = None
        self.direct_decode = True
        self.image_shape = None

    def _yield_to_decoder(self):
        if self.interrupt():
            raise _ReadInterrupted()

    def start(self, folder, start, stop):
        if self.worker is None:
            self.stop.clear()
            self.worker = threading.Thread(target=self._read, args=(folder, start, stop),
                                           name="hud-batch-reader", daemon=True)
            self.worker.start()

    def finish(self):
        if self.worker is not None:
            self.stop.set()
            self.worker.join()
            self.worker = None

    def discard(self):
        self.finish()
        self.results.clear()

    def _read(self, folder, start, stop):
        from ..perf import set_thread_eco_qos
        set_thread_eco_qos()
        _background_images.reader = self
        try:
            with processing_work(self._yield_to_decoder, self.interrupt):
                while not self.stop.is_set() and start + len(self.results) < stop:
                    self._yield_to_decoder()
                    image = folder / f"frame_{start + len(self.results) + 1:04d}.jpg"
                    # Windows can briefly deny reads during the atomic publish.
                    # A readable JPEG end marker is required before asking OCR.
                    try:
                        with image.open("rb") as stream:
                            stream.seek(-2, os.SEEK_END)
                            complete = stream.read(2) == b"\xff\xd9"
                    except OSError:
                        complete = False
                    if not complete:
                        self.stop.wait(.04)
                        continue
                    reading = self.analyze(str(image))
                    if reading == {"state": EVENT_IDLE}:
                        # analyze_frame returns only this key on an imread failure.
                        # Retry after the completed batch has been validated.
                        return
                    self.results[image] = reading
        except _ReadInterrupted:
            return
        except Exception:
            # The foreground reader can retry this image once the batch is
            # complete, preserving its normal error and fallback semantics.
            logger.debug("Early HUD read deferred to the completed batch", exc_info=True)


class HUDDetector:
    """Detect game events by reading HUD elements from video frames."""

    def __init__(self):
        from .templates import TemplateEngine
        # HUD screen checks use calibration and region colors only.
        self.engine = TemplateEngine(load_templates=False)

    def _frame_batches(self, video_path: str, fps: int, output_dir: str, *, private_scan=False, early_reads=None):
        """Yield completed, private batches; release their files after consumption."""
        if fps <= 0:
            raise ValueError("Frame sampling rate must be positive")
        batch_size = max(1, int(fps * _BATCH_SECONDS)) if _can_batch_frames(video_path) else None
        hardware = decode_options(video_path)
        expected_total = _expected_sample_count(video_path, fps) if hardware or batch_size else 0
        start = 0
        jpeg_options = ["-q:v", "3", "-threads", "1"]
        low_scan = False
        if private_scan and controlled_work_active():
            from ..api.settings_api import get_config_value
            low_scan = get_config_value("resource_mode") == "low"
        if low_scan:
            # The HUD reader consumes decoded pixels. Standard entropy tables
            # avoid an image-sized allocation and preserve those pixels.
            jpeg_options.extend(["-huffman", "default"])
        preview = current_review_samples() if low_scan else None
        if hardware and hardware.download_before_sampling and fps == 1 and batch_size and expected_total and preview:
            try:
                if preview.reserve(video_path):
                    previous_count = batch_size
                    for frames in preview.batches(video_path, output_dir, batch_size, expected_total, hardware,
                                                  jpeg_options, early_reads=early_reads):
                        yield start, frames
                        previous_count = len(frames)
                        start += previous_count
                    if previous_count < batch_size:
                        return
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                if early_reads is not None:
                    early_reads.discard()
                preview.close()
                logger.info("Continuing ordinary HUD extraction at sample %s: %s", start, error)
        while True:
            checkpoint()
            command = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                       "-threads", "1", "-filter_threads", "1"]
            sampling = f"fps={fps}"
            if private_scan and batch_size is None and video_playback_start(video_path):
                # scan_video labels its first sample zero, like local audio analysis.
                # A fractional track delay otherwise moves the fps sampling bins.
                sampling = f"setpts=PTS-STARTPTS,{sampling}"
            seek = 0
            if start:
                # Retain the preceding keyframe and let fps choose on absolute
                # timestamps, including for variable-rate or long-GOP input.
                seek = max(0, (start - 2) / fps)
                sampling += f",trim=start_pts={start}:end_pts={start + batch_size},setpts=PTS-STARTPTS"
            output = [*jpeg_options, "-start_number", str(start + 1)]
            if batch_size is not None:
                output += ["-frames:v", str(batch_size)]
            with TemporaryDirectory(prefix=".hud_batch_", dir=output_dir) as staging:
                folder = Path(staging)
                output.append(str(folder / "frame_%04d.jpg"))

                def discard_partial():
                    for image in folder.glob("frame_*.jpg"):
                        image.unlink(missing_ok=True)

                def extract(decoder, seek_seconds):
                    flags = decoder.input_args if decoder else ()
                    filters = decoder.sample_filter(sampling) if decoder else sampling
                    seek_args = ["-ss", f"{seek_seconds:.9f}", "-noaccurate_seek", "-copyts", "-start_at_zero"] if seek_seconds else []
                    result = run_media([*command, *seek_args, *flags, "-i", video_path, "-vf", filters, *output],
                                       timeout=300, on_interrupted=discard_partial)
                    if result.returncode:
                        raise RuntimeError("HUD frame extraction failed: " +
                                           result.stderr.decode("utf-8", errors="replace")[-300:])
                    frames = sorted(folder.glob("frame_*.jpg"), key=lambda path: int(path.stem[6:]))
                    for index, path in enumerate(frames, start+1):
                        if path.name != f"frame_{index:04d}.jpg" or not path.stat().st_size:
                            raise ValueError("HUD decoder returned an incomplete JPEG sequence")
                    return frames

                def sample(decoder):
                    position = seek
                    lookback = _BATCH_SECONDS
                    required = min(expected_total - start, batch_size or expected_total)
                    while True:
                        frames = extract(decoder, position)
                        # A seek inside a gap can land after the start of this
                        # interval. Extend only its preroll, keeping the output
                        # clock fixed. Ordinary batches finish on the first try.
                        if position <= 0 or len(frames) >= required:
                            break
                        discard_partial()
                        position = max(0, position - lookback)
                        lookback *= 2
                    if decoder and ((start == 0 and not frames) or len(frames) < required):
                        raise ValueError("Hardware HUD decoder stopped before the expected end of video")
                    return frames

                while True:
                    try:
                        produced = sample(hardware)
                        break
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        if hardware is None:
                            raise
                        logger.info("Retrying the current HUD batch after decoder failure: %s", error)
                        hardware = hardware.fallback()
                        discard_partial()
                if produced:
                    yield start, produced
                start += len(produced)
            if batch_size is None or len(produced) < batch_size:
                break

    def extract_frames(self, video_path: str, fps: int = 1,
                       output_dir: str | None = None) -> list[str]:
        """Extract JPEGs at the requested cadence and return their paths in display order."""
        video_path = os.path.abspath(video_path)
        if output_dir is None:
            output_dir = os.path.join(os.path.dirname(video_path),
                                      f"_hud_frames_{os.path.basename(video_path).replace('.mp4', '')}")
        os.makedirs(output_dir, exist_ok=True)
        frames = []
        for _, batch in self._frame_batches(video_path, fps, output_dir):
            for frame in batch:
                checkpoint()
                destination = Path(output_dir) / frame.name
                frame.replace(destination)
                frames.append(str(destination))
        logger.info(f"Extracted {len(frames)} frames at {fps}fps")
        return frames

    def analyze_frame(self, frame_path: str) -> dict:
        """Analyze a single frame for HUD events.

        Returns dict with detected events and confidence signals.
        """
        checkpoint()
        frame = _read_hud_image(frame_path)
        if frame is None:
            return {"state": EVENT_IDLE}

        h, w = frame.shape[:2]
        result = {
            "state": EVENT_IDLE,
            "kill_feed": None,
            "health_pct": None,
            "health_critical": False,
            "squad_reviving": False,
            "squad_eliminated": False,
        }

        # --- Full-frame checks (death, extraction, loading, postgame) ---
        if self.engine.is_death_screen(frame):
            result["state"] = EVENT_DEATH
            return result

        if self.engine.is_run_complete(frame):
            result["state"] = EVENT_POSTGAME
            return result

        if self.engine.is_exfiltrated_screen(frame):
            result["state"] = EVENT_EXTRACTION
            return result

        if self.engine.is_deploy_screen(frame):
            result["state"] = EVENT_LOADING
            return result

        if self.engine.is_lobby(frame):
            result["state"] = EVENT_LOADING
            return result

        # --- Health bar analysis (pixel colors) ---
        result["health_pct"] = self._read_health_bar(frame)
        result["health_critical"] = (result["health_pct"] is not None
                                     and result["health_pct"] < 30)

        # --- Kill feed OCR (center-bottom region) ---
        kill_text = self._read_kill_feed(frame)
        if kill_text:
            result["kill_feed"] = kill_text
            if "RUNNER" in kill_text.upper():
                result["state"] = EVENT_PVP_KILL
            elif "COMBATANT" in kill_text.upper():
                result["state"] = EVENT_PVE_KILL
            elif "FINISHER" in kill_text.upper():
                result["state"] = EVENT_COMBAT

        # --- Squad status OCR (left panel) ---
        squad_text = self._read_squad_status(frame)
        if squad_text:
            if "REVIVING" in squad_text.upper():
                result["squad_reviving"] = True
                if result["state"] == EVENT_IDLE:
                    result["state"] = EVENT_REVIVE
            if "ELIMINATED" in squad_text.upper():
                result["squad_eliminated"] = True

        # --- Close call detection ---
        if result["health_critical"] and result["state"] in (EVENT_IDLE, EVENT_PVE_KILL):
            result["state"] = EVENT_CLOSE_CALL

        return result

    def _read_health_bar(self, frame: np.ndarray) -> float | None:
        """Read health percentage from the health bar pixel colors.

        The health bar transitions from green (full) → yellow → red (low).
        Returns estimated health percentage (0-100), or None if not detected.
        """
        h, w = frame.shape[:2]
        x1 = int(w * HEALTH_BAR_CROP[0])
        y1 = int(h * HEALTH_BAR_CROP[1])
        x2 = int(w * HEALTH_BAR_CROP[2])
        y2 = int(h * HEALTH_BAR_CROP[3])
        bar = frame[y1:y2, x1:x2]

        if bar.size == 0:
            return None

        # Convert to HSV for better color detection
        hsv = cv2.cvtColor(bar, cv2.COLOR_BGR2HSV)

        # Health bar is bright colored pixels on a dark background
        # Mask out dark pixels (background, empty bar segments)
        bright_mask = hsv[:, :, 2] > 60  # Value > 60

        if bright_mask.sum() < 10:
            return None

        # Count green vs red pixels in the bright region
        hue = hsv[:, :, 0]
        sat = hsv[:, :, 1]
        bright_and_sat = bright_mask & (sat > 40)

        if bright_and_sat.sum() < 5:
            return None

        hues = hue[bright_and_sat]
        # Green hues: 35-85, Red hues: 0-15 or 165-180, Yellow: 15-35
        green_pct = np.sum((hues > 35) & (hues < 85)) / len(hues) * 100
        red_pct = np.sum((hues < 15) | (hues > 165)) / len(hues) * 100

        # Also estimate by how far the bright pixels extend (bar fill)
        col_brightness = bright_and_sat.any(axis=0)
        if col_brightness.sum() == 0:
            return None

        # The bar fills from left to right
        fill_pct = col_brightness.sum() / len(col_brightness) * 100

        # Combine color + fill for estimate
        if red_pct > 50:
            return min(fill_pct, 25)  # Mostly red = low health
        elif green_pct > 50:
            return max(fill_pct, 50)  # Mostly green = healthy
        else:
            return fill_pct  # Mixed = mid health

    def _read_kill_feed(self, frame: np.ndarray) -> str | None:
        """Read kill feed text from the center-bottom HUD region.

        Looks for: "RUNNER ELIM", "COMBATANT ELIM", "FINISHER"
        """
        h, w = frame.shape[:2]
        x1 = int(w * KILL_FEED_CROP[0])
        y1 = int(h * KILL_FEED_CROP[1])
        x2 = int(w * KILL_FEED_CROP[2])
        y2 = int(h * KILL_FEED_CROP[3])
        crop = frame[y1:y2, x1:x2]

        if crop.size == 0:
            return None

        # Check if there's any bright text in this region
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        bright_pixels = np.sum(gray > 150)
        total_pixels = gray.size

        # If less than 1% of pixels are bright, no text present
        if bright_pixels / total_pixels < 0.01:
            return None

        # OCR the region
        try:
            pil_crop = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            # Upscale for better OCR
            scale = max(1, 800 // pil_crop.width)
            if scale > 1:
                pil_crop = pil_crop.resize(
                    (pil_crop.width * scale, pil_crop.height * scale),
                    Image.LANCZOS
                )
            text = _ocr_sync(pil_crop)
            if text and len(text.strip()) > 3:
                return text.strip()
        except Exception as e:
            logger.debug(f"Kill feed OCR failed: {e}")

        return None

    def _read_squad_status(self, frame: np.ndarray) -> str | None:
        """Read squad status text from the left panel.

        Looks for: "REVIVING...", "ELIMINATED"
        """
        h, w = frame.shape[:2]
        # Left panel: 0-25% width, 58-78% height
        x1 = 0
        y1 = int(h * 0.58)
        x2 = int(w * 0.25)
        y2 = int(h * 0.78)
        crop = frame[y1:y2, x1:x2]

        if crop.size == 0:
            return None

        # Check for colored status text (green REVIVING, red ELIMINATED)
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)

        # Look for bright green (REVIVING) or bright red (ELIMINATED) text
        green_mask = (hsv[:, :, 0] > 35) & (hsv[:, :, 0] < 85) & \
                     (hsv[:, :, 1] > 100) & (hsv[:, :, 2] > 150)
        red_mask = ((hsv[:, :, 0] < 15) | (hsv[:, :, 0] > 165)) & \
                   (hsv[:, :, 1] > 100) & (hsv[:, :, 2] > 150)

        has_green = green_mask.sum() > 50
        has_red = red_mask.sum() > 50

        if not has_green and not has_red:
            return None

        # OCR the region
        try:
            pil_crop = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            scale = max(1, 800 // pil_crop.width)
            if scale > 1:
                pil_crop = pil_crop.resize(
                    (pil_crop.width * scale, pil_crop.height * scale),
                    Image.LANCZOS
                )
            text = _ocr_sync(pil_crop)
            if text:
                return text.strip()
        except Exception as e:
            logger.debug(f"Squad status OCR failed: {e}")

        return None

    def scan_video(self, video_path: str, fps: int = 1) -> list[dict]:
        """Scan entire video and return timestamped events.

        Returns list of dicts: [{timestamp: int, ...analysis_fields}]
        """
        if fps <= 0:
            raise ValueError("Frame sampling rate must be positive")
        events = []
        try:
            scratch = TemporaryDirectory(prefix=".hud_frames_", dir=Path(video_path).resolve().parent)
        except PermissionError:
            scratch = TemporaryDirectory(prefix=".hud_frames_")  # Read-only archive
        with scratch as directory:
            prepared = current_review_samples()
            interrupt = current_interrupt_guard()
            early = _EarlyHUDReads(self.analyze_frame, interrupt) if interrupt is not None else None
            if early is not None:
                early.committed = events
            for start, frames in self._frame_batches(os.path.abspath(video_path), fps, directory,
                                                     private_scan=True, early_reads=early):
                for i, frame_path in enumerate(frames, start):
                    checkpoint()
                    result = early.results.pop(frame_path, None) if early is not None else None
                    if result is None:
                        result = self.analyze_frame(str(frame_path))
                    result["timestamp"] = i / fps
                    if prepared is not None:
                        prepared.clip_samples.observe(i / fps, result["state"])
                    events.append(result)
                    if (i + 1) % 60 == 0:
                        logger.info("Scanned %s HUD frames", i + 1)

        logger.info(f"Scan complete: {len(events)} frames, "
                     f"{sum(1 for e in events if e['state'] != EVENT_IDLE)} non-idle")
        return events
