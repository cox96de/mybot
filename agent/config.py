"""Centralized config loaded from environment."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _get(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _get_int(key: str, default: int) -> int:
    raw = os.environ.get(key, "").strip()
    return int(raw) if raw else default


DISCORD_BOT_TOKEN: str = _get("DISCORD_BOT_TOKEN")

OPENROUTER_API_KEY: str = _get("OPENROUTER_API_KEY")
OPENROUTER_BASE_URL: str = _get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

CHAT_MODEL: str = _get("CHAT_MODEL", "openai/gpt-4o-mini")
REFLECT_MODEL: str = _get("REFLECT_MODEL", "openai/gpt-4o-mini")
DECIDE_MODEL: str = _get("DECIDE_MODEL", "openai/gpt-4o-mini")

OPENAI_API_KEY: str = _get("OPENAI_API_KEY")
IMAGE_MODEL: str = _get("IMAGE_MODEL", "gpt-image-1")

STATE_DIR: Path = Path(_get("STATE_DIR", "./state")).resolve()
AVATAR_DIR: Path = Path(_get("AVATAR_DIR", "./avatars")).resolve()

PER_USER_DAILY_BUDGET: int = _get_int("PER_USER_DAILY_BUDGET", 50)
PROACTIVE_LOOP_MINUTES: int = _get_int("PROACTIVE_LOOP_MINUTES", 5)
SHORT_TERM_TURNS: int = _get_int("SHORT_TERM_TURNS", 12)
MEMORY_TOP_K: int = _get_int("MEMORY_TOP_K", 8)

LOG_LEVEL: str = _get("LOG_LEVEL", "INFO")

USERS_DIR: Path = STATE_DIR / "users"
GLOBAL_STATE_FILE: Path = STATE_DIR / "global.json"


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
