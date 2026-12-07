"""
/smstest — send one test SMS through an agent's Google Voice account.

Verifies the whole SMS path end to end (cookies → voiceclient api2thread/
sendsms → delivery) without running a campaign. The campaign SMS itself
lives in scripts (📩 SMS text) and is gated by P1_SMS_ENABLED.

Usage:
  /smstest +1XXXXXXXXXX                default text, every agent tries
  /smstest +1XXXXXXXXXX some text      custom text
"""
import html
import re
import time

from loguru import logger
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

_USAGE = (
    "📩 <b>SMS test</b>\n"
    "<code>/smstest +1XXXXXXXXXX [text]</code>\n"
    "Sends one SMS from an authenticated account on every online agent "
    "and reports the API result."
)


def _esc(value) -> str:
    return html.escape(str(value if value is not None else "—"))


async def smstest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None:
        return
    text = (msg.text or "").strip()
    parts = text.split(maxsplit=2)
    phone = parts[1] if len(parts) > 1 else ""
    sms_text = parts[2] if len(parts) > 2 else "Test message from AI caller"
    if not re.fullmatch(r"\+\d{10,15}", phone or ""):
        await msg.reply_text(_USAGE, parse_mode="HTML")
        return

    bus = context.bot_data.get("bus")
    if bus is None:
        await msg.reply_text("⚠️ Controller has no bus connection.")
        return
    agents = [a for a in await bus.list_agents() if a.get("role") == "agent"]
    if not agents:
        await msg.reply_text("⚠️ No online agents.")
        return

    status = await msg.reply_text(
        f"📩 Sending test SMS to <code>{_esc(phone)}</code> from "
        f"{len(agents)} agent(s)…",
        parse_mode="HTML",
    )
    group = await bus.new_results_group()
    job_owner = {}
    try:
        for a in agents:
            jid = await bus.dispatch_job(a["agent_id"], {
                "type": "send_sms",
                "params": {"phone": phone, "text": sms_text},
            })
            job_owner[jid] = a["agent_id"]

        lines = []
        pending = set(job_owner.values())
        deadline = time.time() + 40
        while pending and time.time() < deadline:
            for _eid, res in await bus.consume_results(group, block_ms=2000):
                if res.get("kind") != "sms_result":
                    continue
                aid = res.get("agent_id", "?")
                pending.discard(aid)
                if res.get("ok"):
                    lines.append(
                        f"✅ <b>{_esc(aid)}</b>: sent — "
                        f"<code>{_esc(str(res.get('info'))[:160])}</code>"
                    )
                else:
                    lines.append(
                        f"❌ <b>{_esc(aid)}</b>: {_esc(res.get('error'))}"
                    )
        for aid in pending:
            lines.append(f"⏱ <b>{_esc(aid)}</b>: no reply (timeout)")
        await status.edit_text(
            "\n".join(lines) or "No results.",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    finally:
        try:
            await bus.destroy_results_group(group)
        except Exception:
            pass


def register_smstest_handlers(application):
    application.add_handler(CommandHandler("smstest", smstest_command))
    logger.info("Registered smstest handler")
