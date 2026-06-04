"""OpenRouter LLM client with retries, JSON mode, and graceful degradation."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from loguru import logger

from . import config


class LLMError(Exception):
    pass


_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=config.OPENROUTER_BASE_URL,
            timeout=60.0,
            headers={
                "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
                "HTTP-Referer": "https://github.com/pika-agent",
                "X-Title": "Pika Discord Agent",
            },
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def chat(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    json_mode: bool = False,
    temperature: float = 0.8,
    max_retries: int = 3,
) -> str:
    """Call OpenRouter chat completions. Returns assistant text content.

    Raises LLMError on persistent failure.
    """
    if not config.OPENROUTER_API_KEY:
        raise LLMError("OPENROUTER_API_KEY not set")

    payload: dict[str, Any] = {
        "model": model or config.CHAT_MODEL,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = await _get_client().post("/chat/completions", json=payload)
            if resp.status_code >= 500 or resp.status_code == 429:
                raise LLMError(f"upstream {resp.status_code}: {resp.text[:200]}")
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise LLMError("empty content")
            return content
        except Exception as e:  # noqa: BLE001
            last_err = e
            backoff = 1.5 ** attempt
            logger.warning(
                "LLM call failed (attempt {}/{}): {}; retrying in {:.1f}s",
                attempt + 1,
                max_retries,
                e,
                backoff,
            )
            await asyncio.sleep(backoff)
    raise LLMError(f"all retries failed: {last_err}")


async def chat_json(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.4,
) -> dict[str, Any] | None:
    """Call chat with JSON mode and parse. Returns None on failure (caller should degrade)."""
    try:
        raw = await chat(
            messages,
            model=model,
            json_mode=True,
            temperature=temperature,
        )
        return json.loads(raw)
    except LLMError as e:
        logger.warning("chat_json LLM error: {}", e)
        return None
    except json.JSONDecodeError as e:
        logger.warning("chat_json parse error: {}", e)
        return None
