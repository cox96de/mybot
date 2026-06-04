"""CLI for Pika — both stateless one-shot subcommands (agent-friendly) and an interactive REPL.

All subcommands share the same on-disk state under STATE_DIR, identical to
what bot.py uses. Every invocation is a fresh process; nothing is held in
memory between calls (short-term conversation is persisted to disk).

Subcommands:
  chat             one turn: read user message, return bot reply
  debug            print identity / profile / relationship for a user
  nudge            force a proactive decision for a user (bypass cooldown/budget)
  proactive-tick   run one tick of the eligibility-based proactive loop
  users            list known users
  reset            delete all state for a user
  repl             interactive shell (human-friendly)

Examples:
  python cli.py chat   --uid alice "hello"
  python cli.py chat   --uid alice --json "what should I call you?"
  python cli.py debug  --uid alice
  python cli.py debug  --uid alice --json
  python cli.py nudge  --uid alice
  python cli.py users
  python cli.py reset  --uid alice --yes
  python cli.py repl   --uid alice

Exit codes:
  0  success
  1  runtime failure (LLM error, IO error, etc.)
  2  bad arguments
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from loguru import logger

from agent import avatar, brain, config, llm, memory, proactive


# ---------- mock client for avatar ----------
class _FakeUser:
    async def edit(self, *, avatar: bytes | None = None) -> None:  # noqa: ARG002
        pass


class _FakeClient:
    user = _FakeUser()


_fake_client = _FakeClient()


# ---------- helpers ----------
def _isatty() -> bool:
    return sys.stdout.isatty()


def _c(code: str, s: str) -> str:
    if not _isatty():
        return s
    return f"\033[{code}m{s}\033[0m"


def _emit_json(obj: Any) -> None:
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


async def _send_dm_print(uid: str, text: str) -> None:
    """Mocked DM send for non-interactive subcommands.

    Doesn't print on stdout — proactive results are surfaced via the JSON
    return value instead, so stdout stays parseable.
    """
    return None


async def _send_dm_repl(uid: str, text: str) -> None:
    print(_c("35", f"[bot reached out → {uid}] ") + text)


# ---------- one-shot subcommands ----------
async def cmd_chat(args: argparse.Namespace) -> int:
    uid = args.uid
    msg = args.message
    if not msg:
        msg = sys.stdin.read().strip()
    if not msg:
        print("error: empty message", file=sys.stderr)
        return 2

    memory.ensure_user(uid, args.username or f"cli-{uid}")
    memory.append_short_term(uid, "user", msg)
    memory.mark_user_message(uid)
    memory.reset_cooldown_after_user_reply(uid)

    try:
        reply = await brain.reply(uid, msg)
    except Exception as e:  # noqa: BLE001
        logger.exception("reply failed")
        print(f"error: {e}", file=sys.stderr)
        return 1

    memory.append_short_term(uid, "assistant", reply)

    # synchronous reflect & avatar — agent expects state changes to be
    # observable immediately on the next subprocess call.
    reflect_ok = True
    try:
        await brain.reflect(uid, msg, reply)
    except Exception as e:  # noqa: BLE001
        logger.warning("reflect failed: {}", e)
        reflect_ok = False
    try:
        await avatar.maybe_generate_avatar(uid, _fake_client)
    except Exception as e:  # noqa: BLE001
        logger.warning("avatar step failed: {}", e)

    if args.json:
        _emit_json(
            {
                "uid": uid,
                "user_message": msg,
                "reply": reply,
                "reflect_ok": reflect_ok,
                "relationship": memory.read_relationship(uid),
                "avatar_locked_by": memory.avatar_locked_by(),
            }
        )
    else:
        print(reply)
    return 0


async def cmd_debug(args: argparse.Namespace) -> int:
    uid = args.uid
    memory.ensure_user(uid, args.username or f"cli-{uid}")
    identity = memory.read_identity(uid)
    profile = memory.read_profile(uid)
    rel = memory.read_relationship(uid)
    short_term = memory.get_short_term(uid)
    memories = memory.top_memories(uid)

    if args.json:
        _emit_json(
            {
                "uid": uid,
                "bot_identity_md": identity,
                "user_profile_md": profile,
                "relationship": rel,
                "short_term": short_term,
                "top_memories": memories,
                "avatar_locked_by": memory.avatar_locked_by(),
            }
        )
    else:
        print(_c("33", "── bot_identity.md ──"))
        print(identity or "(empty)")
        print(_c("33", "── user_profile.md ──"))
        print(profile or "(empty)")
        print(_c("33", "── relationship.json ──"))
        print(json.dumps(rel, indent=2, ensure_ascii=False))
        print(_c("33", f"── short_term ({len(short_term)} turns) ──"))
        for t in short_term:
            print(f"  {t.get('role')}: {t.get('content')}")
        print(_c("33", f"── top memories ({len(memories)}) ──"))
        for m in memories:
            print(f"  [{m.get('kind')}] (s={m.get('salience')}) {m.get('content')}")
    return 0


async def cmd_nudge(args: argparse.Namespace) -> int:
    uid = args.uid
    memory.ensure_user(uid, args.username or f"cli-{uid}")
    decision = await proactive.force_run_for(uid, _send_dm_print)
    if args.json:
        _emit_json({"uid": uid, **decision})
    else:
        print(
            f"reach_out={decision.get('reach_out')} "
            f"sent={decision.get('sent')} "
            f"why={decision.get('why')!r}"
        )
        if decision.get("reach_out") and decision.get("message"):
            print(_c("35", "[would send] ") + decision["message"])
        if decision.get("error"):
            print(f"error: {decision['error']}", file=sys.stderr)
    return 0


async def cmd_proactive_tick(args: argparse.Namespace) -> int:
    """Run one tick of the eligibility-based loop. Mostly for parity with bot.py behavior."""
    eligible = proactive.pick_eligible_users(limit=10)
    sent: list[dict[str, Any]] = []

    async def _capture_send(uid: str, text: str) -> None:
        sent.append({"uid": uid, "message": text})

    await proactive.run_once(_capture_send)

    if args.json:
        _emit_json({"eligible_before_tick": eligible, "sent": sent})
    else:
        print(f"eligible: {eligible}")
        for s in sent:
            print(_c("35", f"[sent → {s['uid']}] ") + s["message"])
        if not sent:
            print("(no message sent this tick)")
    return 0


def cmd_users(args: argparse.Namespace) -> int:
    g = memory.load_global()
    users = memory.list_known_users()
    if args.json:
        _emit_json(
            {
                "known_user_ids": users,
                "avatar_locked_by": g.get("avatar_locked_by_user"),
                "started_at": g.get("started_at"),
            }
        )
    else:
        if not users:
            print("(no users yet)")
        else:
            locked = g.get("avatar_locked_by_user")
            for uid in users:
                marker = " (avatar holder)" if uid == locked else ""
                print(f"{uid}{marker}")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    uid = args.uid
    if not args.yes:
        print(f"refusing to delete user `{uid}` without --yes", file=sys.stderr)
        return 2
    deleted = memory.delete_user(uid)
    if args.json:
        _emit_json({"uid": uid, "deleted": deleted})
    else:
        print(f"deleted={deleted} uid={uid}")
    return 0


# ---------- REPL (preserved from previous version) ----------
HELP_TEXT = """commands:
  !switch <uid>          switch current user
  !users                 list known users
  !debug                 print identity / profile / relationship
  !nudge                 force a proactive decision
  !proactive on [s] | off  toggle background proactive loop
  !reset                 wipe current user's state (with confirmation)
  !help                  this help
  !quit                  exit
"""


class _ReplState:
    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.proactive_task: asyncio.Task | None = None


async def _proactive_loop(interval_sec: float) -> None:
    try:
        while True:
            await asyncio.sleep(interval_sec)
            try:
                await proactive.run_once(_send_dm_repl)
            except Exception as e:  # noqa: BLE001
                logger.exception("proactive tick failed: {}", e)
    except asyncio.CancelledError:
        raise


def _start_proactive(state: _ReplState, interval_sec: float) -> None:
    if state.proactive_task and not state.proactive_task.done():
        print(_c("90", "(already running)"))
        return
    state.proactive_task = asyncio.create_task(_proactive_loop(interval_sec))
    print(_c("90", f"(proactive loop on, every {interval_sec}s)"))


def _stop_proactive(state: _ReplState) -> None:
    if state.proactive_task and not state.proactive_task.done():
        state.proactive_task.cancel()
        print(_c("90", "(proactive loop off)"))


async def _read_line(prompt: str) -> str | None:
    try:
        return await asyncio.to_thread(input, prompt)
    except EOFError:
        return None


async def cmd_repl(args: argparse.Namespace) -> int:
    uid = args.uid
    if not uid:
        try:
            uid = input("user id (any string, e.g. 'alice'): ").strip()
        except EOFError:
            uid = ""
        if not uid:
            print("user id required", file=sys.stderr)
            return 2

    memory.ensure_user(uid, args.username or f"cli-{uid}")
    print(_c("90", f"hi, you are user `{uid}`. type `!help` for commands. Ctrl+D or !quit to exit."))
    if memory.avatar_locked_by():
        print(_c("90", f"(global avatar already locked by user {memory.avatar_locked_by()})"))

    state = _ReplState(uid)
    if args.proactive:
        _start_proactive(state, args.proactive_interval)

    try:
        while True:
            line = await _read_line(_c("32", f"[{state.uid}] > "))
            if line is None:
                print()
                break
            line = line.strip()
            if not line:
                continue

            if line.startswith("!"):
                parts = line.split()
                cmd = parts[0].lower()
                if cmd in ("!quit", "!exit"):
                    break
                if cmd == "!help":
                    print(HELP_TEXT)
                    continue
                if cmd == "!users":
                    cmd_users(argparse.Namespace(json=False))
                    continue
                if cmd == "!debug":
                    await cmd_debug(argparse.Namespace(uid=state.uid, username=None, json=False))
                    continue
                if cmd == "!nudge":
                    await cmd_nudge(argparse.Namespace(uid=state.uid, username=None, json=False))
                    continue
                if cmd == "!switch":
                    if len(parts) < 2:
                        print("usage: !switch <uid>")
                        continue
                    state.uid = parts[1]
                    memory.ensure_user(state.uid, f"cli-{state.uid}")
                    print(_c("90", f"switched to {state.uid}"))
                    continue
                if cmd == "!proactive":
                    if len(parts) < 2 or parts[1] not in ("on", "off"):
                        print("usage: !proactive on|off [interval_seconds]")
                        continue
                    if parts[1] == "off":
                        _stop_proactive(state)
                    else:
                        interval = float(parts[2]) if len(parts) >= 3 else 30.0
                        _start_proactive(state, interval)
                    continue
                if cmd == "!reset":
                    confirm = await _read_line(f"really wipe `{state.uid}`? (y/N): ")
                    if (confirm or "").strip().lower() == "y":
                        memory.delete_user(state.uid)
                        memory.ensure_user(state.uid, f"cli-{state.uid}")
                        print(_c("90", "wiped + re-initialized."))
                    continue
                print(f"unknown command: {cmd} (try !help)")
                continue

            # normal turn
            memory.append_short_term(state.uid, "user", line)
            memory.mark_user_message(state.uid)
            memory.reset_cooldown_after_user_reply(state.uid)
            try:
                reply = await brain.reply(state.uid, line)
            except Exception as e:  # noqa: BLE001
                logger.exception("reply failed: {}", e)
                reply = "…something went wrong."
            print(_c("36", f"[bot → {state.uid}] ") + reply)
            memory.append_short_term(state.uid, "assistant", reply)

            asyncio.create_task(_safe_reflect(state.uid, line, reply))
            asyncio.create_task(_safe_avatar(state.uid))
    finally:
        _stop_proactive(state)
        await asyncio.sleep(0)
    return 0


async def _safe_reflect(uid: str, user_msg: str, bot_msg: str) -> None:
    try:
        await brain.reflect(uid, user_msg, bot_msg)
    except Exception as e:  # noqa: BLE001
        logger.exception("reflect failed: {}", e)


async def _safe_avatar(uid: str) -> None:
    try:
        await avatar.maybe_generate_avatar(uid, _fake_client)
    except Exception as e:  # noqa: BLE001
        logger.exception("avatar failed: {}", e)


# ---------- entry ----------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pika CLI (stateless subcommands + REPL)")
    parser.add_argument("--log-level", default=None, help="override LOG_LEVEL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chat = sub.add_parser("chat", help="one chat turn")
    p_chat.add_argument("--uid", required=True)
    p_chat.add_argument("--username", default=None)
    p_chat.add_argument("--json", action="store_true", help="emit JSON")
    p_chat.add_argument("message", nargs="?", default=None, help="user message; if omitted, read from stdin")

    p_debug = sub.add_parser("debug", help="dump identity/profile/relationship")
    p_debug.add_argument("--uid", required=True)
    p_debug.add_argument("--username", default=None)
    p_debug.add_argument("--json", action="store_true")

    p_nudge = sub.add_parser("nudge", help="force a proactive decision (bypass cooldown/budget)")
    p_nudge.add_argument("--uid", required=True)
    p_nudge.add_argument("--username", default=None)
    p_nudge.add_argument("--json", action="store_true")

    p_tick = sub.add_parser("proactive-tick", help="run one eligibility-based proactive tick")
    p_tick.add_argument("--json", action="store_true")

    p_users = sub.add_parser("users", help="list known users")
    p_users.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="delete all state for a user")
    p_reset.add_argument("--uid", required=True)
    p_reset.add_argument("--yes", action="store_true", help="confirm")
    p_reset.add_argument("--json", action="store_true")

    p_repl = sub.add_parser("repl", help="interactive shell")
    p_repl.add_argument("--uid", default=None)
    p_repl.add_argument("--username", default=None)
    p_repl.add_argument("--proactive", action="store_true")
    p_repl.add_argument("--proactive-interval", type=float, default=30.0)

    return parser


_DISPATCH = {
    "chat": cmd_chat,
    "debug": cmd_debug,
    "nudge": cmd_nudge,
    "proactive-tick": cmd_proactive_tick,
    "repl": cmd_repl,
}

_SYNC_DISPATCH = {
    "users": cmd_users,
    "reset": cmd_reset,
}


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    logger.remove()
    level = args.log_level or config.LOG_LEVEL
    logger.add(sys.stderr, level=level)

    config.ensure_dirs()

    rc: int
    try:
        if args.cmd in _SYNC_DISPATCH:
            rc = _SYNC_DISPATCH[args.cmd](args)
        else:
            handler = _DISPATCH[args.cmd]
            try:
                rc = asyncio.run(handler(args))
            finally:
                try:
                    asyncio.run(llm.aclose())
                except Exception:  # noqa: BLE001
                    pass
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)


if __name__ == "__main__":
    main()
