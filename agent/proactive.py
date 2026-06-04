"""Proactive outreach loop.

Runs every PROACTIVE_LOOP_MINUTES. For each tick:
- sweep all known users: if a previous proactive was sent and the user has
  been silent for > cooldown × 2, count it as another ignored attempt and
  bump the cooldown — that's the actual back-off mechanism (don't depend on
  the LLM noticing the silence).
- then pick eligible users (cooldown elapsed, under daily budget, not stuck-ignored)
- shuffle and pick at most one
- ask LLM whether to reach out; send DM if yes
"""
from __future__ import annotations

import random
from datetime import datetime, timezone

from loguru import logger

from . import brain, memory


MAX_CONSECUTIVE_IGNORED = 5
# how many cooldown periods of silence count as "another ignore"
IGNORE_BUMP_FACTOR = 2.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _minutes_since(iso_str: str | None) -> float:
    if not iso_str:
        return float("inf")
    try:
        ts = datetime.fromisoformat(iso_str)
    except ValueError:
        return float("inf")
    return (_now() - ts).total_seconds() / 60.0


def _sweep_silent_ignores() -> None:
    """For every known user where a proactive message went unanswered for
    more than cooldown × IGNORE_BUMP_FACTOR, bump consecutive_ignored and
    double the cooldown. This is the real back-off — independent of whether
    the LLM chose to reach out again.
    """
    for uid in memory.list_known_users():
        rel = memory.read_relationship(uid)
        if not rel:
            continue
        last_proactive = rel.get("last_proactive_ts")
        if not last_proactive:
            continue
        last_interaction = rel.get("last_interaction_ts")
        # user has interacted since the last proactive — nothing to count
        if last_interaction and last_interaction >= last_proactive:
            continue
        cd = float(rel.get("proactive_cooldown_min", 30))
        silent_min = _minutes_since(last_proactive)
        if silent_min < cd * IGNORE_BUMP_FACTOR:
            continue
        # already capped — leave it
        if int(rel.get("consecutive_ignored", 0)) >= MAX_CONSECUTIVE_IGNORED:
            continue
        rel["consecutive_ignored"] = int(rel.get("consecutive_ignored", 0)) + 1
        rel["proactive_cooldown_min"] = min(int(cd) * 2, 24 * 60)
        # advance "last_proactive_ts" so the same silence isn't double-counted
        # next tick — we mark this passive bump as if a proactive happened now
        rel["last_proactive_ts"] = _now().isoformat()
        memory.write_relationship(uid, rel)
        logger.info(
            "proactive: silent-ignore bump uid={} consec={} cooldown={}min",
            uid,
            rel["consecutive_ignored"],
            rel["proactive_cooldown_min"],
        )


def pick_eligible_users(limit: int = 1) -> list[str]:
    out: list[str] = []
    users = memory.list_known_users()
    random.shuffle(users)
    for uid in users:
        rel = memory.read_relationship(uid)
        if not rel:
            continue
        # never reach out before they've ever spoken to us
        if not rel.get("last_interaction_ts"):
            continue
        # backed off
        if int(rel.get("consecutive_ignored", 0)) >= MAX_CONSECUTIVE_IGNORED:
            continue
        # budget
        if not memory.can_spend_proactive(uid):
            continue
        # cooldown
        cd = float(rel.get("proactive_cooldown_min", 30))
        last_action = max(
            _minutes_since(rel.get("last_proactive_ts")),
            _minutes_since(rel.get("last_interaction_ts")),
        )
        # require some quiet time since last interaction too — don't barge in
        if _minutes_since(rel.get("last_interaction_ts")) < cd:
            continue
        if _minutes_since(rel.get("last_proactive_ts")) < cd:
            continue
        out.append(uid)
        if len(out) >= limit:
            break
    return out


async def run_once(send_dm) -> None:
    """One tick of the loop. `send_dm(uid, text)` is async, provided by bot.py."""
    # First: do the time-based back-off sweep so the eligibility filter sees
    # up-to-date consecutive_ignored / cooldown values.
    _sweep_silent_ignores()

    candidates = pick_eligible_users(limit=1)
    if not candidates:
        return
    uid = candidates[0]
    logger.info("proactive: considering uid={}", uid)
    memory.increment_proactive_spend(uid)
    decision = await brain.decide_proactive(uid)
    if not decision.get("reach_out"):
        logger.info("proactive: skip uid={} reason={}", uid, decision.get("why"))
        return
    msg = decision.get("message", "").strip()
    if not msg:
        logger.info("proactive: empty message, skip")
        return
    try:
        await send_dm(uid, msg)
    except Exception as e:  # noqa: BLE001
        logger.warning("proactive send failed for {}: {}", uid, e)
        return
    memory.mark_proactive_sent(uid)
    memory.append_memory(
        uid,
        kind="self",
        content=f"I reached out: {msg}  (reason: {decision.get('why', '')})",
        salience=0.4,
    )
    logger.info("proactive: sent uid={} why={}", uid, decision.get("why"))


async def force_run_for(uid: str, send_dm) -> dict:
    """Force a proactive decision for a specific user, bypassing cooldown/budget.

    Used by the !nudge debug command. Returns the decision dict (with extra
    keys 'sent' and 'error') so callers can echo it back to the user.
    """
    logger.info("proactive(force): considering uid={}", uid)
    decision = await brain.decide_proactive(uid)
    out = {**decision, "sent": False, "error": None}
    if not decision.get("reach_out"):
        # Even when the LLM chooses not to send, count this as an ignored
        # attempt so the back-off still progresses on subsequent nudges.
        rel = memory.read_relationship(uid)
        if rel.get("last_proactive_ts"):
            last_interaction = rel.get("last_interaction_ts")
            last_proactive = rel.get("last_proactive_ts")
            # only bump if the user hasn't interacted since the last proactive
            if not last_interaction or last_interaction < last_proactive:
                if int(rel.get("consecutive_ignored", 0)) < MAX_CONSECUTIVE_IGNORED:
                    rel["consecutive_ignored"] = int(rel.get("consecutive_ignored", 0)) + 1
                    rel["proactive_cooldown_min"] = min(
                        int(rel.get("proactive_cooldown_min", 30)) * 2, 24 * 60
                    )
                    memory.write_relationship(uid, rel)
        return out
    msg = decision.get("message", "").strip()
    if not msg:
        out["error"] = "empty message"
        return out
    try:
        await send_dm(uid, msg)
        out["sent"] = True
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return out
    memory.mark_proactive_sent(uid)
    memory.append_memory(
        uid,
        kind="self",
        content=f"I reached out (nudged): {msg}  (reason: {decision.get('why', '')})",
        salience=0.4,
    )
    return out
