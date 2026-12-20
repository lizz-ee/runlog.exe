"""Interruptible FFmpeg and ffprobe stages for background media work."""

from dataclasses import dataclass
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

from .perf import BG_CREATIONFLAGS
from .decode_adapter import IntegratedAdapter
from .processing_control import active_time, checkpoint, controlled_work_active, should_pause_or_cancel


@lru_cache(maxsize=32)
def _probe_sampling_source(path, size, modified_ns):
    # Size and mtime form part of the key, including when capture recovery
    # replaces a file in place. Don't cache failed probes.
    result = run_media([
        "ffprobe", "-v", "error", "-select_streams", "v", "-show_data_hash", "sha256", "-show_entries",
        "stream=codec_name,codec_tag_string,extradata_hash,width,height,sample_aspect_ratio,pix_fmt,field_order,color_range,color_transfer,color_space,color_primaries,"
        "start_time,duration,duration_ts,time_base:"
        "stream_disposition=attached_pic:stream_side_data=side_data_type:"
        "format=start_time,duration", "-of", "json", path,
    ], text=True, timeout=15)
    result.check_returncode()
    info = json.loads(result.stdout)
    return info if isinstance(info, dict) else {}


def sampling_info(path):
    """Read stream metadata once for HUD and scrub-preview sampling."""
    try:
        source = Path(path).resolve()
        stat = source.stat()
        return _probe_sampling_source(str(source), stat.st_size, stat.st_mtime_ns)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def video_playback_start(path):
    """Position of a single video track's first frame on the container playback clock."""
    info = sampling_info(path)
    try:
        stream, = info["streams"]
        if stream.get("disposition", {}).get("attached_pic"):
            return 0.0
        delay = float(stream["start_time"]) - float(info["format"]["start_time"])
        return delay if math.isfinite(delay) and delay > 0 else 0.0
    except (KeyError, ValueError, TypeError, OverflowError):
        return 0.0


@dataclass(frozen=True)
class _D3D11Decode:
    download_before_sampling: bool = False
    adapter_index: int | None = None

    @property
    def input_args(self):
        args = ("-xerror", "-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11")
        if self.adapter_index is not None:
            return (*args, "-hwaccel_device", str(self.adapter_index))
        return args

    def fallback(self):
        # A removable or unsupported preferred GPU can leave another working
        # Windows decoder. After the default device, retry on CPU.
        if self.adapter_index is not None:
            return _D3D11Decode(download_before_sampling=self.download_before_sampling)
        return None

    def sample_filter(self, sampling: str) -> str:
        # Early transfers bound pending surfaces in LOW mode and on an
        # explicitly selected secondary GPU. Convert only retained frames.
        download = "hwdownload,format=nv12"
        if self.download_before_sampling or (self.adapter_index is not None and self.adapter_index > 0):
            return f"{download},{sampling},format=yuv420p"
        return f"{sampling},{download},format=yuv420p"


@dataclass(frozen=True, kw_only=True)
class _IntegratedDecode(_D3D11Decode):
    target: IntegratedAdapter
    indexed_review: bool = False
    download_before_sampling: bool = True

    @property
    def input_args(self):
        return ("-xerror", "-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11",
                "-hwaccel_device", self.target)

    def fallback(self):
        return None  # Software is the fallback for an explicit integrated-only request.


def _bind_device(cmd):
    # Resolve a saved hardware identity at launch, including retries after a match.
    if "-hwaccel_device" in cmd:
        return [str(arg.current_index()) if isinstance(arg, IntegratedAdapter) else arg for arg in cmd]
    return cmd


def decode_options(path):
    """Use the video decode engine only for guarded jobs and supported SDR sources."""
    if os.name != "nt" or not controlled_work_active():
        return None
    from .api.settings_api import get_config_value
    if get_config_value("hardware_acceleration") is False:
        return None
    streams = sampling_info(path).get("streams", [])
    if len(streams) != 1:
        return None
    stream = streams[0]
    if (stream.get("codec_name") not in ("h264", "hevc") or stream.get("pix_fmt") != "yuv420p"
            or stream.get("field_order") not in (None, "unknown", "progressive")
            or stream.get("color_range") not in (None, "unknown", "tv")
            or any(stream.get(field) not in (None, "unknown", "bt709", "smpte170m")
                   for field in ("color_transfer", "color_space", "color_primaries"))
            or stream.get("disposition", {}).get("attached_pic")
            or stream.get("side_data_list")):
        return None
    resource_mode = get_config_value("resource_mode")
    if resource_mode == "low" and get_config_value("low_decode_adapter") == "integrated":
        from .decode_adapter import integrated_decode_adapter
        integrated = integrated_decode_adapter()
        if integrated is None:
            return None
        return _IntegratedDecode(target=integrated,
                                 indexed_review=integrated.vendor == 0x1002 and stream["codec_name"] == "hevc")
    adapter = None
    if resource_mode == "balanced":
        from .decode_adapter import preferred_decode_adapter
        adapter = preferred_decode_adapter()
    return _D3D11Decode(download_before_sampling=resource_mode == "low", adapter_index=adapter)


def decode_modes(hardware):
    while hardware is not None:
        yield hardware
        hardware = hardware.fallback()
    yield None


def run_media(cmd, *, timeout, text=False, on_interrupted=None, active_deadline=None,
              input_file=None, output_file=None, on_started=None, input_producer=None):
    """Retry this one command after a match. Callers must supply repeatable commands.

    Only the launching thread controls this child. Reap it and clean up partial
    output before the scheduler reports the worker parked. Time spent parked is
    outside the subprocess timeout. Seekable files stay owned by the caller.
    Each attempt rereads its input and replaces any incomplete output.
    """
    if input_producer is not None and (input_file is not None or text):
        raise ValueError("A packet producer requires a binary input pipe")

    def reset_files():
        if input_file is not None:
            input_file.seek(0)
        if output_file is not None:
            output_file.seek(0)
            output_file.truncate()

    output_target = subprocess.PIPE if output_file is None else output_file
    if not controlled_work_active() and input_producer is None:
        reset_files()
        return subprocess.run(_bind_device(cmd), stdin=input_file, stdout=output_target, stderr=subprocess.PIPE,
                              text=text, timeout=timeout)

    while True:
        reset_files()
        checkpoint()
        if active_deadline is not None and active_time() >= active_deadline:
            raise subprocess.TimeoutExpired(cmd, timeout)
        source = subprocess.PIPE if input_producer is not None else input_file
        with subprocess.Popen(
            _bind_device(cmd), stdin=source if source is not None else subprocess.DEVNULL,
            stdout=output_target, stderr=subprocess.PIPE,
            text=text, errors="replace" if text else None, creationflags=BG_CREATIONFLAGS,
        ) as process:
            deadline = time.monotonic() + timeout
            feeder = None
            errors = []
            try:
                if on_started is not None:
                    on_started()
                if input_producer is not None:
                    stopped = threading.Event()
                    pipe = process.stdin
                    process.stdin = None  # Only the producer owns/closes this pipe.

                    def feed():
                        try:
                            with pipe:
                                input_producer(pipe, stopped)
                        except Exception as error:
                            errors.append(error)

                    feeder = threading.Thread(target=feed, name="review-packet-reader", daemon=True)
                    try:
                        feeder.start()
                    except RuntimeError:
                        feeder = None
                        pipe.close()
                        raise
                while not should_pause_or_cancel():
                    remaining = deadline - time.monotonic()
                    if active_deadline is not None:
                        remaining = min(remaining, active_deadline - active_time())
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    try:
                        stdout, stderr = process.communicate(timeout=min(0.2, remaining))
                        if feeder is not None:
                            stopped.set()
                            feeder.join()
                            if errors and not process.returncode:
                                raise RuntimeError("Could not stream the complete review batch") from errors[0]
                        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if feeder is not None:
                    stopped.set()
                if process.poll() is None:
                    process.kill()
                    process.communicate()
                if feeder is not None:
                    feeder.join()  # Killing the child unblocks any in-flight pipe write.
        if on_interrupted is not None:
            on_interrupted()


def write_media(cmd, destination, *, timeout, minimum_bytes=1, input_file=None, output_file=None):
    """Publish completed output atomically, preserving any existing good copy."""
    destination = Path(destination)
    temporary = destination.with_name(f".runlog-{uuid.uuid4().hex}{destination.suffix}")
    try:
        result = run_media(
            [*cmd, str(temporary)], timeout=timeout, text=True, input_file=input_file, output_file=output_file,
            on_interrupted=lambda: temporary.unlink(missing_ok=True),
        )
        if result.returncode:
            raise RuntimeError(f"FFmpeg failed for {destination.name}: {result.stderr[-300:].strip()}")
        if not temporary.is_file() or temporary.stat().st_size < minimum_bytes:
            raise ValueError(f"FFmpeg produced no usable {destination.name}")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
