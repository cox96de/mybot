"""Pika Discord agent entrypoint."""
from __future__ import annotations

import asyncio
import sys

import discord
from discord.ext import tasks
from loguru import logger

from agent import avatar, brain, config, llm, memory, proactive


# ---------- logging ----------
logger.remove()
logger.add(sys.stdout, level=config.LOG_LEVEL)


# ---------- discord client ----------
intents = discord.Intents.default()
intents.messages = True
intents.message_content = True
intents.dm_messages = True

client = discord.Client(intents=intents)


async def _send_dm(uid: str, text: str) -> None:
    user = await client.fetch_user(int(uid))
    await user.send(text)


@client.event
async def on_ready() -> None:
    logger.info("logged in as {} (id={})", client.user, client.user.id if client.user else "?")
    config.ensure_dirs()
    if not proactive_loop.is_running():
        proactive_loop.start()


@client.event
async def on_message(message: discord.Message) -> None:
    # ignore self & bots
    if message.author.bot:
        return
    # only DMs
    if not isinstance(message.channel, discord.DMChannel):
        return

    uid = str(message.author.id)
    username = getattr(message.author, "name", "")
    text = (message.content or "").strip()
    if not text:
        return

    memory.ensure_user(uid, username)

    # debug commands — handled before normal chat flow
    if text.startswith("!"):
        await _handle_debug_command(message, uid, text)
        return

    # short-term context: include the user message before generating reply
    memory.append_short_term(uid, "user", text)
    memory.mark_user_message(uid)
    memory.reset_cooldown_after_user_reply(uid)

    async with message.channel.typing():
        try:
            reply_text = await brain.reply(uid, text)
        except Exception as e:  # noqa: BLE001
            logger.exception("reply failed: {}", e)
            reply_text = "…my head went somewhere for a sec. say that again?"

    try:
        await message.channel.send(reply_text)
    except Exception as e:  # noqa: BLE001
        logger.warning("failed to send reply: {}", e)
        return

    memory.append_short_term(uid, "assistant", reply_text)

    # background tasks
    asyncio.create_task(_safe_reflect(uid, text, reply_text))
    asyncio.create_task(_safe_avatar(uid))


async def _safe_reflect(uid: str, user_msg: str, bot_msg: str) -> None:
    try:
        await brain.reflect(uid, user_msg, bot_msg)
    except Exception as e:  # noqa: BLE001
        logger.exception("reflect crashed: {}", e)


async def _safe_avatar(uid: str) -> None:
    try:
        await avatar.maybe_generate_avatar(uid, client)
    except Exception as e:  # noqa: BLE001
        logger.exception("avatar crashed: {}", e)


# ---------- debug commands ----------
async def _send_chunked(channel: discord.abc.Messageable, header: str, body: str) -> None:
    """Discord limits messages to 2000 chars. Chunk safely with code blocks."""
    MAX = 1900
    if not body:
        body = "(empty)"
    await channel.send(header)
    for i in range(0, len(body), MAX):
        chunk = body[i : i + MAX]
        await channel.send(f"```\n{chunk}\n```")


async def _handle_debug_command(message: discord.Message, uid: str, text: str) -> None:
    cmd = text.split()[0].lower()
    channel = message.channel

    if cmd == "!help":
        await channel.send(
            "debug commands:\n"
            "`!debug` — dump my identity / your profile / our relationship\n"
            "`!nudge` — force me to consider reaching out right now (bypasses cooldown/budget)\n"
            "`!help` — this message"
        )
        return

    if cmd == "!debug":
        identity = memory.read_identity(uid) or "(empty)"
        profile = memory.read_profile(uid) or "(empty)"
        import json as _json
        rel = _json.dumps(memory.read_relationship(uid), indent=2, ensure_ascii=False)
        try:
            await _send_chunked(channel, "**bot_identity.md**", identity)
            await _send_chunked(channel, "**user_profile.md**", profile)
            await _send_chunked(channel, "**relationship.json**", rel)
        except Exception as e:  # noqa: BLE001
            logger.warning("debug send failed: {}", e)
            await channel.send(f"debug failed: {e}")
        return

    if cmd == "!nudge":
        await channel.send("…thinking about whether to reach out.")
        try:
            decision = await proactive.force_run_for(uid, _send_dm)
        except Exception as e:  # noqa: BLE001
            logger.exception("nudge failed: {}", e)
            await channel.send(f"nudge crashed: {e}")
            return
        summary = (
            f"reach_out={decision.get('reach_out')} | "
            f"sent={decision.get('sent')} | "
            f"why={decision.get('why')!r}"
        )
        if decision.get("error"):
            summary += f" | error={decision['error']}"
        await channel.send(f"```\n{summary}\n```")
        return

    await channel.send(f"unknown debug command: `{cmd}` (try `!help`)")


@tasks.loop(minutes=config.PROACTIVE_LOOP_MINUTES)
async def proactive_loop() -> None:
    try:
        await proactive.run_once(_send_dm)
    except Exception as e:  # noqa: BLE001
        logger.exception("proactive_loop tick failed: {}", e)


@proactive_loop.before_loop
async def _before_proactive() -> None:
    await client.wait_until_ready()


def main() -> None:
    if not config.DISCORD_BOT_TOKEN:
        logger.error("DISCORD_BOT_TOKEN not set — fill in .env")
        sys.exit(1)
    if not config.OPENROUTER_API_KEY:
        logger.error("OPENROUTER_API_KEY not set — fill in .env")
        sys.exit(1)
    config.ensure_dirs()
    try:
        client.run(config.DISCORD_BOT_TOKEN, log_handler=None)
    finally:
        try:
            asyncio.run(llm.aclose())
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
