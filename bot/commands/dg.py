"""
/dg — live Deepgram key health: balance per key via the Management API.

Reads the keys from the same place the settings screen edits
(Redis gv:settings hash, local settings file as fallback) and probes
/v1/projects + /v1/balance/<id> for each one. This is what tells a dead
quota key (402/403 on connect) apart from a healthy one — with the actual
balance instead of a bare error.
"""
import html
import time

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler
from loguru import logger

from infra.dg_keys import mask_key, parse_keys, check_balance


def _esc(value) -> str:
    return html.escape(str(value if value is not None else "—"))


async def _load_dg_keys(context) -> list[str]:
    overrides = {}
    bus = context.bot_data.get("bus")
    if bus is not None:
        try:
            overrides = await bus.get_settings()
        except Exception as e:
            logger.warning(f"dg: settings load failed: {e}")
    if not overrides:
        from infra.remote_settings import load_local_settings
        overrides = load_local_settings()
    raw = overrides.get("DEEPGRAM_API_KEYS")
    if not raw:
        try:
            import config
            keys = list(getattr(config, "DEEPGRAM_API_KEYS", None) or [])
            if not keys:
                single = getattr(config, "DEEPGRAM_API_KEY", "")
                keys = [single] if single else []
            return keys
        except Exception:
            return []
    return parse_keys(raw)


def _state_line(res: dict) -> str:
    if res.get("ok"):
        bal = res.get("balance")
        cur = str(res.get("currency") or "usd")
        bal_str = f"{bal:.2f} {cur}" if isinstance(bal, (int, float)) else str(bal)
        low = isinstance(bal, (int, float)) and bal <= 0
        mark = "🔴" if low else "🟢"
        return f"{mark} balance <b>{_esc(bal_str)}</b> · {_esc(res.get('project'))}"
    reason = res.get("reason")
    http = res.get("http")
    if reason == "quota":
        return f"🔴 QUOTA (HTTP {_esc(http)}) — top up the balance"
    if reason == "auth":
        return f"🔴 AUTH (HTTP {_esc(http)}) — key dead or suspended"
    return f"🟠 {_esc(res.get('error') or 'error')}"


async def dg_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None:
        return
    keys = await _load_dg_keys(context)
    if not keys:
        await msg.reply_text(
            "🔑 No Deepgram keys configured. Set them in ⚙️ Settings."
        )
        return
    status = await msg.reply_text(f"⏳ Checking {len(keys)} key(s)…")
    lines = [f"🔑 <b>Deepgram keys</b> · {time.strftime('%H:%M:%S')}"]
    healthy = 0
    for key in keys:
        res = check_balance(key)
        if res.get("ok") and (res.get("balance") or 0) > 0:
            healthy += 1
        lines.append(f"• <code>{_esc(mask_key(key))}</code>\n  {_state_line(res)}")
    if healthy == 0:
        lines.append("\n🚨 <b>ALL keys are dead — STT/TTS is down fleet-wide.</b>")
    elif healthy < len(keys):
        lines.append(f"\n⚠️ {healthy}/{len(keys)} key(s) healthy.")
    else:
        lines.append(f"\n✅ {healthy}/{len(keys)} key(s) healthy.")
    try:
        await status.edit_text(
            "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
        )
    except Exception:
        await msg.reply_text("\n".join(lines), parse_mode="HTML")


def register_dg_handlers(application):
    application.add_handler(CommandHandler("dg", dg_command))
    logger.info("Registered dg handler")
