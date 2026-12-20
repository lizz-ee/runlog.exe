"""
Centralized AI client — all Claude API and CLI calls go through here.

Provides:
- CLI binary discovery and environment setup
- CLI management (status, login, logout, update)
- Prompt execution via CLI or API
- Auth routing (CLI vs API decision)
- Model configuration
- Auth failure detection

Future: Ollama / local model support will be added here.
"""

import base64
import json
import os
import shutil
import subprocess
import re
import math
from pathlib import Path
import tempfile
from collections import deque
from typing import Generator
from pydantic import BaseModel

from . import cli_registry
from .config import settings
from .highlight_media import run_media
from .processing_control import active_time, checkpoint


# ═══════════════════════════════════════════════════════════════════════════════
# CLI Binary Management
# ═══════════════════════════════════════════════════════════════════════════════

def find_cli() -> str | None:
    """Find the Claude CLI binary. Returns the path or None."""
    cli_path = shutil.which("claude")
    if cli_path:
        return cli_path

    for candidate in [
        os.path.expanduser("~/.local/bin/claude"),
        os.path.expanduser("~/.local/bin/claude.exe"),
        os.path.expanduser("~/AppData/Local/Programs/claude/claude.exe"),
    ]:
        if os.path.isfile(candidate):
            return candidate

    return None


def cli_env() -> dict:
    """Build environment dict for CLI subprocesses with HOME set correctly.

    The Electron-packaged app may not inherit HOME/USERPROFILE,
    causing the CLI to fail to find its auth credentials.
    """
    env = os.environ.copy()
    home = os.path.expanduser("~")
    env.setdefault("HOME", home)
    env.setdefault("USERPROFILE", home)
    return env


def cli_status() -> dict:
    """Check if Claude CLI is installed, authenticated, and get version.

    Returns: {installed: bool, authenticated: bool, path: str|None, version: str|None}
    """
    cli_path = find_cli()
    if not cli_path:
        return {"installed": False, "authenticated": False, "path": None, "version": None}

    # Verify the binary runs
    env = cli_env()
    version = None
    try:
        result = subprocess.run(
            [cli_path, "--version"],
            capture_output=True, text=True, timeout=10, env=env,
        )
        if result.returncode != 0:
            return {"installed": False, "authenticated": False, "path": cli_path, "version": None}
        version = result.stdout.strip().split(" ")[0]
    except Exception:
        return {"installed": False, "authenticated": False, "path": cli_path, "version": None}

    # Check actual authentication via `claude auth status`
    authenticated = False
    try:
        auth_result = subprocess.run(
            [cli_path, "auth", "status"],
            capture_output=True, text=True, timeout=10, env=env,
        )
        if auth_result.returncode == 0 and auth_result.stdout.strip():
            auth_data = json.loads(auth_result.stdout.strip())
            authenticated = auth_data.get("loggedIn", False)
    except json.JSONDecodeError:
        print(f"[ai_client] CLI auth status returned non-JSON: {auth_result.stdout[:100] if auth_result.stdout else 'empty'}")
    except Exception as e:
        print(f"[ai_client] CLI auth status check failed: {e}")

    return {"installed": True, "authenticated": authenticated, "path": cli_path, "version": version}


def cli_login() -> dict:
    """Launch `claude auth login` to open browser for OAuth. Non-blocking."""
    cli_path = find_cli()
    if not cli_path:
        raise RuntimeError("Claude CLI not found")

    subprocess.Popen(
        [cli_path, "auth", "login"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=cli_env(),
    )
    return {"status": "login_started"}


def cli_logout() -> dict:
    """Log out of Claude CLI."""
    cli_path = find_cli()
    if not cli_path:
        raise RuntimeError("Claude CLI not found")

    result = subprocess.run(
        [cli_path, "auth", "logout"],
        capture_output=True, text=True, timeout=10, env=cli_env(),
    )
    if result.returncode == 0:
        return {"status": "logged_out"}
    raise RuntimeError(f"Logout failed: {result.stderr.strip()}")


def cli_update() -> dict:
    """Update Claude CLI to latest version via npm. Returns new version."""
    result = subprocess.run(
        ["npm", "install", "-g", "@anthropic-ai/claude-code"],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Update failed: {result.stderr.strip()}")

    # Get new version
    cli_path = find_cli()
    new_version = None
    if cli_path:
        try:
            ver_result = subprocess.run(
                [cli_path, "--version"],
                capture_output=True, text=True, timeout=10, env=cli_env(),
            )
            new_version = ver_result.stdout.strip().split(" ")[0]
        except Exception:
            pass

    return {"status": "updated", "version": new_version}


def cli_latest_version() -> str | None:
    """Check the latest published version from npm registry."""
    try:
        from urllib.request import urlopen
        with urlopen("https://registry.npmjs.org/@anthropic-ai/claude-code/latest", timeout=3) as response:
            data = json.loads(response.read(65536))
        version = data.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    except Exception:
        pass
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# Model Configuration
# ═══════════════════════════════════════════════════════════════════════════════

MODEL_HAIKU_API = "claude-haiku-4-5-20251001"
MODEL_SONNET_API = "claude-sonnet-4-6"


def get_model_capabilities(model_id: str) -> dict:
    """Use known image/schema capabilities and conservative limits for unknown IDs.

    Reference: https://platform.claude.com/docs/en/build-with-claude/vision
    Model selection remains the user's choice; this lookup performs no API request.
    """
    standard = {MODEL_HAIKU_API, "claude-haiku-4-5", MODEL_SONNET_API}
    high_resolution = {"claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"}
    known = model_id in standard or model_id in high_resolution
    return {"known": known, "max_image_edge": 2576 if model_id in high_resolution else 1568,
            "max_images": (600 if model_id in high_resolution or model_id == MODEL_SONNET_API
                           else 100 if model_id in standard else None),
            "structured_output": known}


def get_model_config(purpose: str = "capture") -> dict:
    """Get configured model names for API and CLI.

    Args:
        purpose: "capture" for Phase 1/2 analysis, "uplink" for chat/briefings.

    Returns: {"api": "claude-sonnet-4-6", "cli": "sonnet"}
    """
    try:
        from .api.settings_api import get_config_value
        if purpose == "uplink":
            model = get_config_value("uplink_model") or get_config_value("model") or "haiku"
            override = get_config_value("uplink_model_id")
        else:
            model = get_config_value("model") or "sonnet"
            override = get_config_value("capture_model_id")
    except Exception:
        model = "haiku" if purpose == "uplink" else "sonnet"
        override = None

    alias = "haiku" if model == "haiku" else "sonnet"
    api_id = MODEL_HAIKU_API if alias == "haiku" else MODEL_SONNET_API
    if isinstance(override, str) and override.strip():
        api_id = override.strip()
        if len(api_id) > 120 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", api_id):
            raise ValueError("Invalid configured API model ID")
    return {"api": api_id, "cli": alias, "capabilities": get_model_capabilities(api_id)}


# ═══════════════════════════════════════════════════════════════════════════════
# Auth Failure Detection
# ═══════════════════════════════════════════════════════════════════════════════

_AUTH_FAILURES = ["not logged in", "please run /login", "authentication required"]


def is_auth_failure(text: str) -> bool:
    """Check if CLI output indicates an authentication failure."""
    lower = text.lower()
    return any(phrase in lower for phrase in _AUTH_FAILURES)


# ═══════════════════════════════════════════════════════════════════════════════
# CLI Prompt Execution
# ═══════════════════════════════════════════════════════════════════════════════

def run_cli_prompt(
    prompt: str,
    *,
    model: str | None = None,
    purpose: str = "capture",
    work_dir: str | None = None,
    allowed_tools: list[str] | None = None,
    timeout: int = 300,
    dangerously_skip_permissions: bool = False,
) -> str:
    """Execute a prompt via the Claude CLI. Blocks until complete.

    Args:
        prompt: The full prompt text.
        model: Override model name (e.g. "haiku", "sonnet"). If None, uses config.
        purpose: "capture" or "uplink" — determines default model.
        work_dir: Directory to grant CLI file access to (--add-dir).
        allowed_tools: List of allowed tools (e.g. ["Read"]).
        timeout: Max seconds to wait.
        dangerously_skip_permissions: Pass --dangerously-skip-permissions flag.

    Returns: CLI stdout as string.
    Raises: RuntimeError on failure.
    """
    cli_path = find_cli()
    if not cli_path:
        raise RuntimeError("Claude CLI not found")

    if model is None:
        model = get_model_config(purpose)["cli"]

    cmd = [cli_path, "-p", prompt, "--model", model]
    if dangerously_skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if work_dir:
        cmd.extend(["--add-dir", work_dir])
    if allowed_tools:
        cmd.extend(["--allowedTools"] + allowed_tools)

    try:
        completed = cli_registry.run_command(cmd, timeout=timeout, env=cli_env())
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"CLI timed out after {timeout}s") from error
    result = completed.stdout.decode("utf-8", errors="replace").strip()
    error_text = completed.stderr.decode("utf-8", errors="replace").strip()
    if is_auth_failure(result) or is_auth_failure(error_text):
        raise RuntimeError("Claude CLI is not authenticated. Go to SYS.CONFIG and click LOGIN, or run `claude auth login` in your terminal.")
    if completed.returncode:
        detail = error_text or result or f"exit code {completed.returncode}"
        raise RuntimeError(f"Claude CLI failed: {detail[:500]}")
    return result


async def run_cli_prompt_async(
    prompt: str,
    *,
    model: str | None = None,
    purpose: str = "capture",
    work_dir: str | None = None,
    allowed_tools: list[str] | None = None,
    timeout: int = 300,
) -> str:
    """Async wrapper for run_cli_prompt — runs in a thread executor."""
    import asyncio
    import functools

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None,
        functools.partial(
            run_cli_prompt,
            prompt,
            model=model,
            purpose=purpose,
            work_dir=work_dir,
            allowed_tools=allowed_tools,
            timeout=timeout,
        ),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# API Prompt Execution
# ═══════════════════════════════════════════════════════════════════════════════

# The legacy helper defaults to the standard-resolution tier. API requests choose
# their configured model's image edge through get_model_capabilities().
_API_IMAGE_MAX_EDGE = 1568


def _encode_image_for_api(path: str, max_edge: int = _API_IMAGE_MAX_EDGE) -> tuple[str, str]:
    """Return (media_type, base64) for an image, shrinking it to max_edge on the
    long side first. Falls back to the raw file bytes if Pillow can't read it."""
    try:
        import io

        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
            if max(w, h) > max_edge:
                scale = max_edge / float(max(w, h))
                im = im.convert("RGB").resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.Resampling.LANCZOS,
                )
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=90)
                return "image/jpeg", base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        pass
    with open(path, "rb") as f:
        data = f.read()
    ext = path.rsplit(".", 1)[-1].lower()
    media_type = "image/jpeg" if ext in ("jpg", "jpeg") else (
        f"image/{ext}" if ext in ("png", "gif", "webp") else "image/png")
    return media_type, base64.b64encode(data).decode("utf-8")


def _video_sample_times(duration: float, max_frames: int, events: list[dict], *, end_padding=0.25) -> list[float]:
    """Reserve whole-timeline coverage before distributing optional event samples."""
    end = max(0.0, duration - min(end_padding, duration / 2))
    if max_frames == 1:
        return [end]
    hints = sorted({float(event["t"]) for event in events if isinstance(event, dict)
                    and type(event.get("t")) in (int, float) and math.isfinite(event["t"])
                    and 0 <= event["t"] <= end})
    base_count = max(2, math.ceil(max_frames * 0.6)) if hints else max_frames
    points = {round(index * end / (base_count - 1), 3) for index in range(base_count)}
    candidates = sorted({round(min(end, max(0, timestamp + offset)), 3)
                         for timestamp in hints for offset in (-3, 0, 1)} - points)
    budget = max_frames - len(points)
    if candidates and budget:
        if budget == 1 or len(candidates) == 1:
            points.add(candidates[len(candidates) // 2])
        else:
            count = min(budget, len(candidates))
            points.update(candidates[round(index * (len(candidates) - 1) / (count - 1))]
                          for index in range(count))
    return sorted(points)


def _load_video_event_hints(video_path: str) -> list[dict]:
    path = Path(video_path + ".events")
    if not path.is_file():
        return []
    # Keep optional hints bounded. The timeline samples still cover omitted intervals.
    limit = 1024 * 1024
    with path.open("rb") as stream:
        if path.stat().st_size > limit:
            head = stream.read(limit // 2).rsplit(b"\n", 1)[0]
            stream.seek(-limit // 2, os.SEEK_END)
            tail = stream.read(limit // 2).split(b"\n", 1)[-1]
            raw = head + b"\n" + tail
        else:
            raw = stream.read(limit)
    events = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
        except ValueError:
            continue
    return events


def _coverage_order(points: list[float]) -> list[float]:
    if len(points) < 3:
        return points
    ordered = [points[0], points[-1]]
    intervals = deque([(1, len(points) - 2)])
    while intervals:
        left, right = intervals.popleft()
        if left > right:
            continue
        middle = (left + right) // 2
        ordered.append(points[middle])
        intervals.extend(((left, middle - 1), (middle + 1, right)))
    return ordered


def _fit_video_jpeg(path: Path, byte_budget: int, deadline: float) -> bool:
    checkpoint()
    if active_time() >= deadline:
        return False
    if path.stat().st_size <= byte_budget:
        return True
    import io
    from PIL import Image
    with Image.open(path) as original:
        image = original.convert("RGB")
    for _ in range(6):
        for quality in (85, 70, 55, 40):
            checkpoint()
            if active_time() >= deadline:
                return False
            encoded = io.BytesIO()
            image.save(encoded, "JPEG", quality=quality)
            if encoded.tell() <= byte_budget:
                path.write_bytes(encoded.getvalue())
                return True
        image = image.resize((max(1, round(image.width * 0.75)), max(1, round(image.height * 0.75))),
                             Image.Resampling.LANCZOS)
    return False


def sample_video_frames(video_path: str, output_dir: str, *, max_frames: int = 48,
                        max_edge: int = 1280, max_pixels: int = 1280 * 720,
                        max_bytes: int = 12 * 1024 * 1024, timeout: float = 60) -> list[dict]:
    """Extract bounded JPEG samples, including the end, without reading MP4 bytes.

    max_bytes bounds the combined base64 image data. Timestamps are seek targets
    in source seconds. Each frame also carries that target visibly when drawtext
    is available. Output files live in an invocation-specific child directory.
    """
    if any(type(value) is not int or value < 1 for value in (max_frames, max_edge, max_pixels, max_bytes)):
        raise ValueError("Video frame and payload budgets must be positive integers")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Video sampling timeout must be positive and finite")
    source = Path(video_path).resolve()
    if not source.is_file():
        raise ValueError("Video source does not exist")
    deadline = active_time() + timeout
    checkpoint()
    probe = run_media(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "stream=width,height,avg_frame_rate:format=duration", "-of", "json", str(source)],
                      text=True, timeout=min(10, timeout), active_deadline=deadline)
    probe.check_returncode()
    metadata = json.loads(probe.stdout)
    duration = float(metadata["format"]["duration"])
    stream = metadata["streams"][0]
    width, height = int(stream["width"]), int(stream["height"])
    if not math.isfinite(duration) or duration <= 0 or width < 1 or height < 1:
        raise ValueError("Video has no finite positive duration or frame dimensions")
    scale = min(1.0, max_edge / width, max_edge / height, math.sqrt(max_pixels / (width * height)))
    scaled_width, scaled_height = max(1, int(width * scale)), max(1, int(height * scale))
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    frames_dir = Path(tempfile.mkdtemp(prefix="video_samples_", dir=destination))
    try:
        hints = _load_video_event_hints(str(source))
    except OSError:
        hints = []
    try:
        numerator, denominator = (float(part) for part in stream.get("avg_frame_rate", "0/1").split("/"))
        end_padding = max(0.25, denominator / numerator * 1.1) if numerator > 0 and denominator > 0 else 0.25
    except (ValueError, ZeroDivisionError):
        end_padding = 0.25
    points = _video_sample_times(duration, max_frames, hints, end_padding=end_padding)
    byte_budget = (max_bytes // max_frames // 4) * 3
    if byte_budget < 1:
        raise ValueError("Video payload budget cannot fit the requested frame count")
    frames = []
    for timestamp in _coverage_order(points):
        checkpoint()
        remaining = deadline - active_time()
        if remaining <= 0:
            break
        path = frames_dir / f"frame_{round(timestamp * 1000):012d}.jpg"
        scale_filter = f"scale={scaled_width}:{scaled_height}"
        timestamp_filter = (f"drawtext=text='{timestamp:.3f}s':x=8:y=8:fontsize=24:fontcolor=white:"
                            "box=1:boxcolor=black@0.5")
        filters = [scale_filter + "," + timestamp_filter, scale_filter]
        for frame_filter in filters:
            checkpoint()
            remaining = deadline - active_time()
            if remaining <= 0:
                break
            command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-threads", "1",
                       "-ss", str(timestamp), "-i", str(source), "-frames:v", "1", "-vf", frame_filter,
                       "-q:v", "5", "-threads", "1", str(path)]
            try:
                result = run_media(command, timeout=min(10, remaining), active_deadline=deadline,
                                   on_interrupted=lambda: path.unlink(missing_ok=True))
            except subprocess.TimeoutExpired:
                break
            if result.returncode == 0 and path.is_file():
                if _fit_video_jpeg(path, byte_budget, deadline):
                    frames.append({"path": str(path), "timestamp_seconds": timestamp,
                                   "timestamp_source": "seek_target"})
                break
            if b"drawtext" not in result.stderr.lower():
                break
        if not any(frame["path"] == str(path) for frame in frames):
            path.unlink(missing_ok=True)
    if not frames:
        raise RuntimeError("No video samples could be extracted within the frame and payload budgets")
    return sorted(frames, key=lambda frame: frame["timestamp_seconds"])


def run_api_prompt(
    prompt: str,
    *,
    images: list[str] | None = None,
    video_path: str | None = None,
    model: str | None = None,
    purpose: str = "capture",
    max_tokens: int = 4096,
    system: str | None = None,
    tools: list | None = None,
    messages: list | None = None,
    response_schema: type[BaseModel] | None = None,
    video_max_frames: int = 48,
    video_max_bytes: int = 12 * 1024 * 1024,
) -> str | object:
    """Execute a prompt via the Claude API. Blocks until complete.

    Args:
        prompt: The text prompt.
        images: List of image file paths to include.
        video_path: Path to a video file to include.
        model: Override model ID. If None, uses config.
        purpose: "capture" or "uplink" — determines default model.
        max_tokens: Maximum response tokens.
        system: System prompt (optional).
        tools: Tool definitions for tool use (optional).
        messages: Full messages array (overrides prompt/images/video if provided).

    Returns: Response text as string, or full response object if tools are provided.
    """
    if not settings.anthropic_api_key:
        raise RuntimeError("No API key configured")

    from anthropic import Anthropic

    if model is None:
        model = get_model_config(purpose)["api"]
    capabilities = get_model_capabilities(model)

    client = Anthropic(api_key=settings.anthropic_api_key)

    # Build messages if not provided directly
    if messages is None:
        content = []

        if images:
            if capabilities["max_images"] is not None and len(images) > capabilities["max_images"]:
                raise ValueError("Image count exceeds the configured model's request limit")
            for path in images:
                checkpoint()
                media_type, b64 = _encode_image_for_api(path, max_edge=capabilities["max_image_edge"])
                content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })

        if video_path:
            frame_budget = video_max_frames
            if capabilities["max_images"] is not None:
                frame_budget = min(frame_budget, capabilities["max_images"] - len(images or []))
            if frame_budget < 1:
                raise ValueError("The model image limit leaves no room for video samples")
            with tempfile.TemporaryDirectory(prefix="runlog_api_video_") as output_dir:
                frames = sample_video_frames(video_path, output_dir, max_frames=frame_budget,
                                             max_bytes=video_max_bytes)
                content.append({"type": "text", "text":
                    "Sparse source-video samples follow with seek targets in seconds. "
                    "Unobserved intervals remain unknown."})
                for frame in frames:
                    checkpoint()
                    content.append({"type": "text", "text":
                        f"Video sample near {frame['timestamp_seconds']:.3f} seconds from the start."})
                    media_type, b64 = _encode_image_for_api(frame["path"], max_edge=capabilities["max_image_edge"])
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": media_type, "data": b64}})

        content.append({"type": "text", "text": prompt})
        messages = [{"role": "user", "content": content}]

    kwargs = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system:
        kwargs["system"] = system
    if tools:
        kwargs["tools"] = tools
    if response_schema is not None and capabilities["structured_output"]:
        # extra_body keeps this compatible with installed SDKs predating output_config.
        kwargs["extra_body"] = {"output_config": {"format": {
            "type": "json_schema", "schema": response_schema.model_json_schema()}}}

    checkpoint()
    try:
        response = client.messages.create(**kwargs)
    finally:
        checkpoint()

    # If tools are defined, return the full response for the caller to handle
    if tools:
        return response

    if response.stop_reason == "max_tokens":
        raise RuntimeError("AI response reached its output token limit before completion")
    if response.stop_reason == "refusal":
        raise RuntimeError("AI declined the extraction request")
    text = "\n".join(block.text for block in response.content if getattr(block, "type", None) == "text").strip()
    if not text:
        raise RuntimeError("AI response contained no text result")
    if response_schema is not None:
        return response_schema.model_validate_json(text, strict=True).model_dump_json(exclude_unset=True)
    return text


def test_api_key(key: str) -> dict:
    """Test an API key by making a minimal API call.

    Returns: {"status": "valid", "response": "..."} or raises.
    """
    if not key.startswith("sk-ant-"):
        raise ValueError("Invalid API key format. Key should start with 'sk-ant-'")

    from anthropic import Anthropic

    client = Anthropic(api_key=key)
    message = client.messages.create(
        model=MODEL_HAIKU_API,
        max_tokens=10,
        messages=[{"role": "user", "content": "Say OK"}],
    )
    return {"status": "valid", "response": message.content[0].text.strip()}


# ═══════════════════════════════════════════════════════════════════════════════
# Auth Routing
# ═══════════════════════════════════════════════════════════════════════════════

def _get_auth_mode() -> str:
    """Get the user's preferred auth mode from settings. Returns 'api' or 'cli'."""
    try:
        from .api.settings_api import get_config_value
        return get_config_value("auth_mode") or "api"
    except Exception:
        return "api"


def has_any_auth() -> bool:
    """Check if any authentication method is available."""
    if settings.anthropic_api_key:
        return True
    return find_cli() is not None


def prefer_cli() -> bool:
    """Returns True if CLI should be used (based on user toggle + availability).

    Priority: user's auth_mode setting > availability fallback.
    """
    mode = _get_auth_mode()
    if mode == "cli":
        # User prefers CLI — use it if available, else fall back to API
        return find_cli() is not None
    else:
        # User prefers API — only use CLI if no API key
        if settings.anthropic_api_key:
            return False
        return find_cli() is not None


def prefer_api() -> bool:
    """Returns True if API should be used (based on user toggle + availability).

    Priority: user's auth_mode setting > availability fallback.
    """
    mode = _get_auth_mode()
    if mode == "api":
        # User prefers API — use it if available, else fall back to CLI
        return bool(settings.anthropic_api_key)
    else:
        # User prefers CLI — only use API if no CLI
        if find_cli() is not None:
            return False
        return bool(settings.anthropic_api_key)
