"""Optional one-shot avatar generation via OpenAI Images API.

OpenRouter currently does not expose image generation, so we use the OpenAI
endpoint directly when OPENAI_API_KEY is provided. Otherwise we fall back to
just storing a description in the user's bot_identity.md.
"""
from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
from loguru import logger

from . import config, memory
from .llm import LLMError, chat


AVATAR_PROMPT_SYSTEM = """You write a single short visual description for a Discord avatar that fits the personality below. 1-2 sentences, concrete and visual (style, colors, vibe). No text in the image. Output only the description, no preface."""


async def _draft_description(uid: str) -> str | None:
    identity = memory.read_identity(uid)
    try:
        text = await chat(
            [
                {"role": "system", "content": AVATAR_PROMPT_SYSTEM},
                {"role": "user", "content": identity},
            ],
            temperature=0.7,
        )
        return text.strip().strip('"').strip()
    except LLMError as e:
        logger.warning("avatar description failed: {}", e)
        return None


async def _generate_image(description: str) -> bytes | None:
    if not config.OPENAI_API_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/images/generations",
                headers={"Authorization": f"Bearer {config.OPENAI_API_KEY}"},
                json={
                    "model": config.IMAGE_MODEL,
                    "prompt": description,
                    "size": "1024x1024",
                    "n": 1,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            b64 = data["data"][0].get("b64_json")
            if b64:
                return base64.b64decode(b64)
            url = data["data"][0].get("url")
            if url:
                img = await client.get(url)
                img.raise_for_status()
                return img.content
    except Exception as e:  # noqa: BLE001
        logger.warning("image generation failed: {}", e)
    return None


def _record_description(uid: str, description: str) -> None:
    md = memory.read_identity(uid)
    pat = re.compile(r"^avatar_description:\s*.*$", re.MULTILINE)
    line = f'avatar_description: "{description}"'
    md = pat.sub(line, md, count=1) if pat.search(md) else md + "\n" + line + "\n"
    memory.write_identity(uid, md)


async def maybe_generate_avatar(uid: str, discord_client) -> None:
    """If avatar not yet locked and this user is onboarded, generate + set globally."""
    if memory.avatar_locked_by():
        return
    rel = memory.read_relationship(uid)
    if not rel.get("onboarded"):
        return

    description = await _draft_description(uid)
    if not description:
        return
    _record_description(uid, description)
    logger.info("avatar description for {}: {}", uid, description)

    img_bytes = await _generate_image(description)
    if img_bytes is None:
        # No key or failure — soft fallback: still lock so we don't keep retrying every turn.
        memory.lock_avatar(uid)
        logger.info("avatar locked by {} (description-only, no image generated)", uid)
        return

    # Save to disk
    config.AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path: Path = config.AVATAR_DIR / f"avatar_{uid}_{ts}.png"
    out_path.write_bytes(img_bytes)

    try:
        await discord_client.user.edit(avatar=img_bytes)
        logger.info("Discord avatar updated globally; locked by {}", uid)
    except Exception as e:  # noqa: BLE001
        logger.warning("failed to set discord avatar: {}", e)

    memory.lock_avatar(uid)
