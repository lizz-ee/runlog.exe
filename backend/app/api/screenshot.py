import asyncio
import base64
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, UploadFile, File, HTTPException
from PIL import Image
import io

from ..config import settings
from ..game_profiles import canonical_shell_name, get_game_profile, shell_identity_instructions
from ..schemas import ParsedScreenshot
from .. import ai_client

router = APIRouter()

PARSE_PROMPT = """Analyze these Marathon (Bungie 2026 extraction shooter) end-of-match screenshots.

The Marathon post-match screen has 3 tabs — you may see one or more of them:

**STATS tab**: Shows the player's character model and key run stats:
- "EXFILTRATED" (green) = survived, or a death/failure indicator
- "Combatant Eliminations" = PvE kills (AI enemies)
- "Runner Eliminations" = PvP kills (other players)
- "Crew Revives" = teammates revived
- "Inventory Value" = total loot value for the run
- "Run Time" = match duration (MM:SS format)
- Player level shown in top-left (green circle with number)
- Top bar shows: level, currency amount (e.g. B28/148), and bullet balance (e.g. $59,385)

**LOADOUT tab**: Shows weapons and gear extracted:
- Primary weapon (slot 1) and Secondary weapon (slot 2) with names and rarity colors
- Backpack grid showing all carried items
- Equipment, Shield, Cores, Implants slots
- "+N Items Collected", "Data Card(s) Uploaded", "+N Items Auto-Vaulted"
- "Report Summary: Exit Successful" or failure
- "Bullet Balance" at bottom with total currency

**PROGRESS tab**: Shows season/faction progression (less important for run tracking):
- Season Level and XP
- Faction ranks (CyAc, NLI, Traxus, Arachne, Sekiguchi Genetics, etc.)

Extract all visible match data and return ONLY valid JSON with these fields:
{
  "survived": true/false (true if "EXFILTRATED" or "Exit Successful" is shown),
  "kills": number or null (sum only when both kill components are readable),
  "combatant_eliminations": number or null (PvE kills, null if unreadable),
  "runner_eliminations": number or null (PvP kills, null if unreadable),
  "deaths": number or null (derive 0/1 only from an unambiguous outcome),
  "assists": number or null (only explicitly displayed assists),
  "crew_revives": number or null (only explicitly displayed Crew Revives),
  "map_name": "string or null",
  "map_variant": "Day" or "Night" only if Dire Marsh and the variant is explicitly shown, otherwise null,
  "duration_seconds": number or null (convert MM:SS Run Time to total seconds),
  "loot_extracted": [{"name": "item name", "value": number}] or null (list visible items from backpack/loadout),
  "loot_value_total": number or null (signed Inventory Value, null if unreadable),
  "runner_name": "string or null" (character class if identifiable),
  "primary_weapon": "string or null" (weapon name from slot 1),
  "secondary_weapon": "string or null" (weapon name from slot 2),
  "items_collected": number or null (the "+N Items Collected" count),
  "items_auto_vaulted": number or null (the "+N Items Auto-Vaulted" count),
  "bullet_balance": number or null (the $ currency shown),
  "raw_text": "brief summary of all key text visible in the screenshots",
  "confidence": "high/medium/low"
}

Use null for every field that is not visible or cannot be read confidently.
Use zero only when a readable zero is actually shown. Crew Revives and assists are distinct.
Return ONLY the JSON object, no markdown, no explanation."""


def screenshot_parse_prompt(profile: dict) -> str:
    return PARSE_PROMPT + "\n" + shell_identity_instructions(profile)


# ── Helpers ──────────────────────────────────────────────────────────



MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
ALLOWED_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

async def _save_upload(file: UploadFile) -> str:
    """Save an uploaded file and return the path."""
    contents = await file.read()
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 50 MB)")

    try:
        img = Image.open(io.BytesIO(contents))
        img.verify()
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid image file: {file.filename}")

    upload_dir = os.path.abspath(settings.media_upload_dir)
    os.makedirs(upload_dir, exist_ok=True)
    if not file.filename or "." not in file.filename:
        raise HTTPException(status_code=400, detail="File extension required. Use: jpg, jpeg, png, or webp")
    ext = file.filename.rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail=f"File type '.{ext}' not allowed. Use: jpg, jpeg, png, or webp")
    filename = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.{ext}"
    filepath = os.path.join(upload_dir, filename)

    with open(filepath, "wb") as f:
        f.write(contents)

    return filepath


async def _call_claude(image_paths: list[str], prompt: str) -> str:
    """Call Claude using CLI first, falling back to API key."""
    abs_paths = [os.path.abspath(p) for p in image_paths]

    if ai_client.prefer_cli():
        # Build CLI prompt with image file reading instructions
        image_instructions = "\n".join(f"- Read the image file at: {p}" for p in abs_paths)
        full_prompt = f"""First, read these image files:
{image_instructions}

Then, analyze the images and follow these instructions:

{prompt}"""
        try:
            return await ai_client.run_cli_prompt_async(
                full_prompt,
                allowed_tools=["Read"],
                timeout=300,
            )
        except RuntimeError as e:
            if ai_client.prefer_api():
                print(f"[screenshot] CLI failed ({e}), falling back to API...")
            else:
                print(f"[screenshot] CLI error: {e}")
                raise HTTPException(status_code=500, detail="Screenshot parsing failed")

    if ai_client.prefer_api():
        return ai_client.run_api_prompt(
            prompt,
            images=abs_paths,
            max_tokens=1024,
        )

    raise HTTPException(
        status_code=500,
        detail="No authentication available. Either install Claude Code (for OAuth) or set ANTHROPIC_API_KEY in .env"
    )


def _extract_json(text: str) -> dict:
    """Extract JSON from Claude's response, stripping markdown fences if present."""
    text = text.strip()

    # Strip markdown code fences
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        text = text.strip()

    # Try to find JSON object in the text
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        text = text[start:end]

    return json.loads(text)


# ── Endpoints ────────────────────────────────────────────────────────

@router.post("/parse", response_model=ParsedScreenshot)
async def parse_screenshot(files: List[UploadFile] = File(...)):
    """Upload one or more Marathon screenshots and parse match data using Claude Vision.

    Uses Claude CLI (OAuth) if available, otherwise falls back to API key.
    For best results, upload both the STATS tab and LOADOUT tab screenshots.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")

    # Save all uploaded images
    saved_paths = []
    for file in files:
        filepath = await _save_upload(file)
        saved_paths.append(filepath)

    # Call Claude (CLI or API)
    try:
        profile = get_game_profile()
        response_text = await _call_claude(saved_paths, screenshot_parse_prompt(profile))
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        print(f"Claude error: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Claude error: {type(e).__name__}")

    # Parse JSON response
    try:
        parsed = _extract_json(response_text)
    except (json.JSONDecodeError, ValueError):
        print(f"[screenshot] Failed to parse Claude response: {response_text[:500]}")
        raise HTTPException(
            status_code=422,
            detail="Could not parse Claude response as JSON"
        )

    result = ParsedScreenshot(**parsed)
    result.runner_name = canonical_shell_name(profile, result.runner_name)
    return result


@router.get("/last-path")
async def get_last_screenshot_path():
    """Get the path of the most recently saved screenshot."""
    upload_dir = settings.media_upload_dir
    if not os.path.exists(upload_dir):
        return {"path": None}

    files = sorted(
        [f for f in os.listdir(upload_dir) if not f.startswith(".")],
        key=lambda f: os.path.getmtime(os.path.join(upload_dir, f)),
        reverse=True,
    )
    if files:
        return {"path": os.path.join(upload_dir, files[0])}
    return {"path": None}
