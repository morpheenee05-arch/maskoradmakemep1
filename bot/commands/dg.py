"""
/dg — live Deepgram key health: real balance + a Listen usability probe.

Two independent checks per key:
  1. Management API balance (/v1/projects + /v1/balance/<id>). Scoped
     (member) keys cannot read it — HTTP 403 there does NOT mean the key
     is dead, only that the balance is invisible.
  2. probe_listen(): open a websocket to /v1/listen exactly like the
     agents' STT does. Its verdict is what actually matters — can the key
     transcribe right now?

Reads the keys from the same place the settings screen edits
(Redis gv:settings hash, local settings file as fallback).
"""
import html
import time

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler
from loguru import logger

from infra.dg_keys import mask_key, parse_keys, check_balance, probe_listen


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


def _balance_line(res: dict) -> str:
    if res.get("ok"):
        bal = res.get("balance")
        cur = str(res.get("currency") or "usd")
        bal_str = f"{bal:.2f} {cur}" if isinstance(bal, (int, float)) else str(bal)
        mark = "🔴" if isinstance(bal, (int, float)) and bal <= 0 else "🟢"
        return f"{mark} balance <b>{_esc(bal_str)}</b> · {_esc(res.get('project'))}"
    http = res.get("http")
    if http == 403:
        # Scoped/member key — management API is off-limits by design.
        return "⚪ balance n/a — scoped key (management API 403)"
    if res.get("reason") == "quota":
        return f"🔴 QUOTA (HTTP {_esc(http)}) — top up the balance"
    if res.get("reason") == "auth":
        return f"🔴 AUTH (HTTP {_esc(http)}) — key dead or suspended"
    if http is not None:
        return f"🟠 HTTP {_esc(http)}: {_esc((res.get('error') or '')[:100])}"
    return f"🟠 {_esc(res.get('error') or 'error')}"


def _probe_line(res: dict) -> str:
    if res.get("ok"):
        return "🟢 STT works (Listen websocket opens)"
    http = res.get("http")
    if res.get("reason") == "quota":
        return f"🔴 STT DEAD — quota (HTTP {_esc(http)}), top up the balance"
    if res.get("reason") == "auth":
        return f"🔴 STT DEAD — key rejected (HTTP {_esc(http)})"
    if http is not None:
        return f"🟠 STT HTTP {_esc(http)}: {_esc((res.get('error') or '')[:100])}"
    return f"🟠 STT {_esc(res.get('error') or 'error')}"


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
    usable = 0
    for key in keys:
        bal = check_balance(key)
        probe = await probe_listen(key)
        if probe.get("ok"):
            usable += 1
        lines.append(
            f"• <code>{_esc(mask_key(key))}</code>\n"
            f"  {_balance_line(bal)}\n  {_probe_line(probe)}"
        )
    if usable == 0:
        lines.append("\n🚨 <b>ALL keys are dead — STT/TTS is down fleet-wide.</b>")
    elif usable < len(keys):
        lines.append(f"\n⚠️ {usable}/{len(keys)} key(s) usable for STT.")
    else:
        lines.append(f"\n✅ {usable}/{len(keys)} key(s) usable for STT.")
    try:
        await status.edit_text(
            "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
        )
    except Exception:
        await msg.reply_text("\n".join(lines), parse_mode="HTML")


def register_dg_handlers(application):
    application.add_handler(CommandHandler("dg", dg_command))
    logger.info("Registered dg handler")
