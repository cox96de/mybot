"""Agent brain: reply, reflect, decide proactive outreach."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from . import config, llm, memory
from .prompts import (
    PROACTIVE_SYSTEM,
    PROACTIVE_USER_TMPL,
    REFLECT_SYSTEM,
    REFLECT_USER_TMPL,
    REPLY_SYSTEM,
    format_memories,
)


FALLBACK_REPLIES = [
    "…sorry, my head went somewhere for a sec. say that again?",
    "hmm, give me a moment — got a bit lost in my own thoughts.",
    "ah, I drifted. what were you saying?",
]


# ---------- reply ----------
async def reply(uid: str, user_message: str) -> str:
    ctx = memory.load_context(uid)
    rel = ctx["relationship"]
    sys_prompt = REPLY_SYSTEM.format(
        identity=ctx["identity"].strip() or "(blank — you don't yet know who you are)",
        profile=ctx["profile"].strip() or "(blank — you barely know this person yet)",
        memories_block=format_memories(ctx["memories"]),
        stage=rel.get("stage", "early"),
        total_messages=rel.get("total_messages", 0),
        last_topic=rel.get("last_topic") or "(none)",
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": sys_prompt}]
    # short-term turns
    for turn in ctx["short_term"]:
        messages.append(turn)
    messages.append({"role": "user", "content": user_message})

    try:
        text = await llm.chat(messages, model=config.CHAT_MODEL, temperature=0.85)
    except llm.LLMError as e:
        logger.warning("reply LLM failed: {}", e)
        # graceful degradation
        idx = rel.get("total_messages", 0) % len(FALLBACK_REPLIES)
        return FALLBACK_REPLIES[idx]

    return text.strip()


# ---------- reflect ----------
async def reflect(uid: str, user_msg: str, bot_msg: str) -> None:
    identity = memory.read_identity(uid)
    profile = memory.read_profile(uid)
    user_prompt = REFLECT_USER_TMPL.format(
        identity=identity, profile=profile, user_msg=user_msg, bot_msg=bot_msg
    )
    result = await llm.chat_json(
        [
            {"role": "system", "content": REFLECT_SYSTEM},
            {"role": "user", "content": user_prompt},
        ],
        model=config.REFLECT_MODEL,
        temperature=0.3,
    )
    if not result:
        return  # silent skip on failure

    try:
        _apply_reflection(uid, result)
    except Exception as e:  # noqa: BLE001
        logger.exception("apply_reflection failed: {}", e)


def _apply_reflection(uid: str, r: dict[str, Any]) -> None:
    """Apply a structured reflection to user files."""
    # 1) profile updates
    profile = memory.read_profile(uid)
    facts = [s.strip() for s in r.get("user_facts_to_add") or [] if s and s.strip()]
    softs = [s.strip() for s in r.get("user_soft_signals_to_add") or [] if s and s.strip()]
    known_name = r.get("user_known_name")
    last_topic = r.get("last_topic")

    if facts or softs or known_name or last_topic:
        profile = _patch_profile_md(profile, facts, softs, known_name, last_topic)
        memory.write_profile(uid, profile)

    # 2) identity updates
    self_upd = r.get("bot_self_update") or {}
    if isinstance(self_upd, dict) and any(self_upd.values()):
        identity = memory.read_identity(uid)
        identity = _patch_identity_md(identity, self_upd)
        memory.write_identity(uid, identity)

    # 3) memorable moment
    moment = r.get("memorable_moment")
    salience = float(r.get("salience") or 0.5)
    # boring-is-not-memorable threshold: don't pollute memory_log with low-signal moments
    if moment and isinstance(moment, str) and moment.strip() and salience >= 0.4:
        memory.append_memory(uid, kind="moment", content=moment.strip(), salience=salience)
    for f in facts:
        memory.append_memory(uid, kind="fact", content=f, salience=max(salience, 0.7))

    # 4) relationship: last_topic + stage progression
    rel = memory.read_relationship(uid)
    if last_topic:
        rel["last_topic"] = last_topic
    rel = _maybe_advance_stage(rel)
    rel["onboarded"] = _is_onboarded(memory.read_identity(uid))
    memory.write_relationship(uid, rel)


# ---------- markdown patching ----------
def _ensure_section(md: str, header: str) -> str:
    if header in md:
        return md
    return md.rstrip() + f"\n\n{header}\n"


def _append_to_section(md: str, header: str, items: list[str]) -> str:
    """Append `- {item}` bullets under section `header`. Skip duplicates."""
    md = _ensure_section(md, header)
    # split into [before header, header line, body until next header]
    pat = re.compile(
        rf"({re.escape(header)}\n)(.*?)(?=^# |\Z)", re.DOTALL | re.MULTILINE
    )
    m = pat.search(md)
    if not m:
        return md
    body = m.group(2)
    existing = {line.lstrip("- ").strip() for line in body.splitlines() if line.strip().startswith("-")}
    new_lines = []
    for it in items:
        if it not in existing:
            new_lines.append(f"- {it}")
    if not new_lines:
        return md
    new_body = body.rstrip() + "\n" + "\n".join(new_lines) + "\n"
    return md[: m.start(2)] + new_body + md[m.end(2) :]


def _set_kv(md: str, key: str, value: str) -> str:
    """Replace `key: ...` line if present, else append after first H1."""
    pat = re.compile(rf"^{re.escape(key)}:\s*.*$", re.MULTILINE)
    line = f"{key}: {value}"
    if pat.search(md):
        return pat.sub(line, md, count=1)
    # append at top
    if md.startswith("#"):
        first_nl = md.find("\n")
        if first_nl == -1:
            return md + "\n" + line + "\n"
        return md[: first_nl + 1] + line + "\n" + md[first_nl + 1 :]
    return line + "\n" + md


def _patch_profile_md(
    md: str,
    facts: list[str],
    softs: list[str],
    known_name: str | None,
    last_topic: str | None,
) -> str:
    if known_name:
        md = _set_kv(md, "known_name", known_name)
    if facts:
        md = _append_to_section(md, "# Facts", facts)
    if softs:
        md = _append_to_section(md, "# Soft Signals", softs)
    if last_topic:
        # set under # Relationship
        if "last_topic:" in md:
            md = re.sub(r"^last_topic:.*$", f"last_topic: {last_topic}", md, count=1, flags=re.MULTILINE)
        else:
            md = _ensure_section(md, "# Relationship") + f"last_topic: {last_topic}\n"
    return md


def _patch_identity_md(md: str, upd: dict[str, Any]) -> str:
    name = upd.get("name")
    trait = upd.get("trait_added")
    voice = upd.get("voice_note")
    mood = upd.get("mood")
    now = datetime.now(timezone.utc).isoformat()

    if name:
        md = _set_kv(md, "name", name)
        # also set chosen_at if previously null
        md = re.sub(r"^chosen_at:\s*null\s*$", f"chosen_at: {now}", md, count=1, flags=re.MULTILINE)
    if trait:
        md = _append_to_section(md, "# Personality", [trait])
    if voice:
        if re.search(r'^voice:\s*".*"$', md, re.MULTILINE):
            md = re.sub(r'^voice:\s*".*"$', f'voice: "{voice}"', md, count=1, flags=re.MULTILINE)
        else:
            md = _set_kv(md, "voice", f'"{voice}"')
    if mood:
        md = _set_kv(md, "mood", mood)
        md = _set_kv(md, "updated_at", now)
    return md


def _is_onboarded(identity_md: str) -> bool:
    name_match = re.search(r"^name:\s*(.+)$", identity_md, re.MULTILINE)
    if not name_match:
        return False
    name = name_match.group(1).strip()
    if not name or name in {"(unset)", "null", "None"}:
        return False
    # count personality bullets
    pat = re.compile(r"# Personality\n(.*?)(?=^# |\Z)", re.DOTALL | re.MULTILINE)
    m = pat.search(identity_md)
    if not m:
        return False
    bullets = [ln for ln in m.group(1).splitlines() if ln.strip().startswith("-")]
    return len(bullets) >= 2


def _maybe_advance_stage(rel: dict[str, Any]) -> dict[str, Any]:
    total = int(rel.get("total_messages", 0))
    cur = rel.get("stage", "early")
    if cur == "early" and total >= 30:
        rel["stage"] = "mid"
        rel["proactive_cooldown_min"] = max(int(rel.get("proactive_cooldown_min", 30)), 240)
    elif cur == "mid" and total >= 120:
        rel["stage"] = "late"
        rel["proactive_cooldown_min"] = max(int(rel.get("proactive_cooldown_min", 240)), 24 * 60)
    return rel


# ---------- proactive decision ----------
async def decide_proactive(uid: str) -> dict[str, Any]:
    ctx = memory.load_context(uid)
    rel = ctx["relationship"]
    user_prompt = PROACTIVE_USER_TMPL.format(
        identity=ctx["identity"].strip() or "(unknown)",
        profile=ctx["profile"].strip() or "(unknown)",
        memories_block=format_memories(ctx["memories"]),
        stage=rel.get("stage", "early"),
        last_interaction_ts=rel.get("last_interaction_ts") or "(never)",
        last_proactive_ts=rel.get("last_proactive_ts") or "(never)",
        consecutive_ignored=rel.get("consecutive_ignored", 0),
        last_topic=rel.get("last_topic") or "(none)",
        now=datetime.now(timezone.utc).isoformat(),
    )
    result = await llm.chat_json(
        [
            {"role": "system", "content": PROACTIVE_SYSTEM},
            {"role": "user", "content": user_prompt},
        ],
        model=config.DECIDE_MODEL,
        temperature=0.6,
    )
    if not result:
        return {"reach_out": False, "why": "llm failed", "message": ""}
    return {
        "reach_out": bool(result.get("reach_out")),
        "why": str(result.get("why", "")),
        "message": str(result.get("message", "")).strip(),
    }
