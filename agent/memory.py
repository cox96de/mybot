"""Per-user file-backed memory.

Layout:
  state/global.json
  state/users/{uid}/bot_identity.md
  state/users/{uid}/user_profile.md
  state/users/{uid}/memory_log.jsonl
  state/users/{uid}/relationship.json
  state/users/{uid}/short_term.json   # last N turns (capped)
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from . import config

# ---------- short-term buffer (file-backed) ----------
def _short_term_path(uid: str) -> Path:
    return _user_dir(uid) / "short_term.json"


def _load_short_term(uid: str) -> deque[dict[str, str]]:
    path = _short_term_path(uid)
    cap = config.SHORT_TERM_TURNS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return deque(data[-cap:], maxlen=cap)
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning("short_term load failed {}: {}", path, e)
    return deque(maxlen=cap)


def _save_short_term(uid: str, dq: deque[dict[str, str]]) -> None:
    _atomic_write(_short_term_path(uid), json.dumps(list(dq), ensure_ascii=False))


def append_short_term(uid: str, role: str, content: str) -> None:
    dq = _load_short_term(uid)
    dq.append({"role": role, "content": content})
    _save_short_term(uid, dq)


def get_short_term(uid: str) -> list[dict[str, str]]:
    return list(_load_short_term(uid))


def clear_short_term(uid: str) -> None:
    _save_short_term(uid, deque(maxlen=config.SHORT_TERM_TURNS))


# ---------- atomic file io ----------
def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        logger.warning("read failed {}: {}", path, e)
        return default


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        logger.warning("read json failed {}: {}", path, e)
        return default


def _write_json(path: Path, obj: Any) -> None:
    _atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False))


# ---------- paths ----------
def _user_dir(uid: str) -> Path:
    return config.USERS_DIR / uid


def _identity_path(uid: str) -> Path:
    return _user_dir(uid) / "bot_identity.md"


def _profile_path(uid: str) -> Path:
    return _user_dir(uid) / "user_profile.md"


def _memlog_path(uid: str) -> Path:
    return _user_dir(uid) / "memory_log.jsonl"


def _rel_path(uid: str) -> Path:
    return _user_dir(uid) / "relationship.json"


# ---------- global state ----------
def load_global() -> dict[str, Any]:
    return _read_json(
        config.GLOBAL_STATE_FILE,
        {
            "started_at": _now_iso(),
            "avatar_locked_by_user": None,
            "known_user_ids": [],
        },
    )


def save_global(state: dict[str, Any]) -> None:
    _write_json(config.GLOBAL_STATE_FILE, state)


def add_known_user(uid: str) -> None:
    g = load_global()
    if uid not in g["known_user_ids"]:
        g["known_user_ids"].append(uid)
        save_global(g)


def list_known_users() -> list[str]:
    return load_global().get("known_user_ids", [])


def avatar_locked_by() -> str | None:
    return load_global().get("avatar_locked_by_user")


def lock_avatar(uid: str) -> None:
    g = load_global()
    g["avatar_locked_by_user"] = uid
    save_global(g)


# ---------- per-user templates ----------
_BLANK_IDENTITY = """# Identity
name: (unset)
chosen_at: null
avatar_description: null

# Personality
core_traits: []
voice: ""
quirks: []

# Current Mood
mood: neutral
updated_at: {now}

# Self Notes
"""

_BLANK_PROFILE = """# User
discord_id: {uid}
discord_username: {username}
known_name: null
nicknames: []

# Facts
# Soft Signals
# Relationship
first_met: {now}
last_topic: null
inside_jokes: []
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_str() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def ensure_user(uid: str, username: str = "") -> None:
    """Initialize per-user files if missing."""
    udir = _user_dir(uid)
    udir.mkdir(parents=True, exist_ok=True)
    ip = _identity_path(uid)
    if not ip.exists():
        _atomic_write(ip, _BLANK_IDENTITY.format(now=_now_iso()))
    pp = _profile_path(uid)
    if not pp.exists():
        _atomic_write(
            pp, _BLANK_PROFILE.format(uid=uid, username=username or "(unknown)", now=_now_iso())
        )
    mp = _memlog_path(uid)
    if not mp.exists():
        _atomic_write(mp, "")
    rp = _rel_path(uid)
    if not rp.exists():
        _write_json(
            rp,
            {
                "stage": "early",
                "first_met": _now_iso(),
                "last_interaction_ts": None,
                "last_proactive_ts": None,
                "consecutive_ignored": 0,
                "proactive_cooldown_min": 30,
                "total_messages": 0,
                "daily_llm_used": 0,
                "daily_llm_reset_date": _today_str(),
                "onboarded": False,
            },
        )
    add_known_user(uid)


# ---------- read helpers ----------
def read_identity(uid: str) -> str:
    return _read_text(_identity_path(uid))


def read_profile(uid: str) -> str:
    return _read_text(_profile_path(uid))


def read_relationship(uid: str) -> dict[str, Any]:
    return _read_json(_rel_path(uid), {})


def write_identity(uid: str, content: str) -> None:
    _atomic_write(_identity_path(uid), content)


def write_profile(uid: str, content: str) -> None:
    _atomic_write(_profile_path(uid), content)


def write_relationship(uid: str, rel: dict[str, Any]) -> None:
    _write_json(_rel_path(uid), rel)


def update_relationship(uid: str, **patch: Any) -> dict[str, Any]:
    rel = read_relationship(uid)
    rel.update(patch)
    write_relationship(uid, rel)
    return rel


# ---------- memory log ----------
def append_memory(
    uid: str,
    *,
    kind: str,
    content: str,
    salience: float = 0.5,
    source_msg_id: str | None = None,
) -> None:
    entry = {
        "ts": _now_iso(),
        "kind": kind,
        "content": content,
        "salience": float(salience),
        "source_msg_id": source_msg_id,
    }
    path = _memlog_path(uid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_memories(uid: str) -> list[dict[str, Any]]:
    path = _memlog_path(uid)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def top_memories(uid: str, k: int | None = None) -> list[dict[str, Any]]:
    """Rank by salience + recency. Simple linear blend."""
    k = k or config.MEMORY_TOP_K
    mems = load_memories(uid)
    if not mems:
        return []
    now = time.time()

    def score(m: dict[str, Any]) -> float:
        try:
            ts = datetime.fromisoformat(m["ts"]).timestamp()
        except Exception:  # noqa: BLE001
            ts = now
        age_days = max(0.0, (now - ts) / 86400.0)
        recency = 1.0 / (1.0 + age_days)
        return float(m.get("salience", 0.5)) * 0.7 + recency * 0.3

    return sorted(mems, key=score, reverse=True)[:k]


# ---------- daily budget ----------
def can_spend_proactive(uid: str) -> bool:
    rel = read_relationship(uid)
    today = _today_str()
    if rel.get("daily_llm_reset_date") != today:
        rel["daily_llm_used"] = 0
        rel["daily_llm_reset_date"] = today
        write_relationship(uid, rel)
    return int(rel.get("daily_llm_used", 0)) < config.PER_USER_DAILY_BUDGET


def increment_proactive_spend(uid: str) -> None:
    rel = read_relationship(uid)
    today = _today_str()
    if rel.get("daily_llm_reset_date") != today:
        rel["daily_llm_used"] = 0
        rel["daily_llm_reset_date"] = today
    rel["daily_llm_used"] = int(rel.get("daily_llm_used", 0)) + 1
    write_relationship(uid, rel)


# ---------- context for reply ----------
def load_context(uid: str) -> dict[str, Any]:
    return {
        "identity": read_identity(uid),
        "profile": read_profile(uid),
        "memories": top_memories(uid),
        "short_term": get_short_term(uid),
        "relationship": read_relationship(uid),
    }


# ---------- relationship event helpers ----------
def mark_user_message(uid: str) -> None:
    rel = read_relationship(uid)
    rel["last_interaction_ts"] = _now_iso()
    rel["consecutive_ignored"] = 0
    rel["total_messages"] = int(rel.get("total_messages", 0)) + 1
    write_relationship(uid, rel)


def mark_proactive_sent(uid: str) -> None:
    rel = read_relationship(uid)
    rel["last_proactive_ts"] = _now_iso()
    rel["consecutive_ignored"] = int(rel.get("consecutive_ignored", 0)) + 1
    # exponential cooldown bump (cap at 24h)
    cur = int(rel.get("proactive_cooldown_min", 30))
    rel["proactive_cooldown_min"] = min(cur * 2, 24 * 60)
    write_relationship(uid, rel)


def reset_cooldown_after_user_reply(uid: str) -> None:
    rel = read_relationship(uid)
    rel["consecutive_ignored"] = 0
    # base cooldown by stage
    stage = rel.get("stage", "early")
    rel["proactive_cooldown_min"] = {"early": 30, "mid": 240, "late": 24 * 60}.get(stage, 30)
    write_relationship(uid, rel)


def delete_user(uid: str) -> bool:
    """Delete all per-user state. Also remove uid from global known list. Returns True if anything was deleted."""
    udir = _user_dir(uid)
    deleted = False
    if udir.exists():
        import shutil
        shutil.rmtree(udir)
        deleted = True
    g = load_global()
    if uid in g.get("known_user_ids", []):
        g["known_user_ids"] = [u for u in g["known_user_ids"] if u != uid]
        deleted = True
    if g.get("avatar_locked_by_user") == uid:
        g["avatar_locked_by_user"] = None
        deleted = True
    save_global(g)
    return deleted
