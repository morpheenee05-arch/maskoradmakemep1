"""
Deepgram API key pool with automatic rotation.

Several Deepgram keys can be active at once (DEEPGRAM_API_KEYS env, or set
remotely from the controller bot). Callers ask the pool for the current
healthy key; when Deepgram rejects one (401/403 auth, 402/429 quota) the
caller marks it bad and the pool hands out the next key on the following
request. Bad keys recover automatically after a cooldown.

The pool is a process-wide singleton (`get_pool()`) shared by the TTS
generator, the STT websocket and the Voice Agent connect.
"""
import re
import threading
import time

from loguru import logger


def parse_keys(raw: str) -> list[str]:
    """Split a comma/space/newline separated blob into clean key strings."""
    if not raw:
        return []
    return [k.strip() for k in re.split(r"[,\s;]+", str(raw)) if k.strip()]


def mask_key(key: str) -> str:
    """ab12...yz — safe to show in logs / Telegram."""
    key = key or ""
    if len(key) <= 8:
        return key[:2] + "…"
    return f"{key[:6]}…{key[-2:]}"


class DGKeyPool:
    """Round-robin pool of Deepgram keys with per-key cooldowns."""

    AUTH_COOLDOWN_SEC = 3600   # 401/403 — key is dead or suspended
    QUOTA_COOLDOWN_SEC = 300   # 402/429 — balance/rate limit, retry soon

    def __init__(self, keys: list[str] | None = None):
        self._lock = threading.Lock()
        self._keys: list[str] = []
        self._bad: dict[str, float] = {}  # key -> cooldown-until (epoch)
        self._idx = 0
        if keys:
            self.set_keys(keys)

    # ── management ────────────────────────────────────────────────────

    def set_keys(self, keys: list[str]):
        keys = [k.strip() for k in keys if k and k.strip()]
        with self._lock:
            changed = keys != self._keys
            self._keys = keys
            self._bad = {k: v for k, v in self._bad.items() if k in keys}
            self._idx = 0
        if changed:
            logger.info(
                f"Deepgram key pool updated: {len(keys)} key(s) "
                f"({', '.join(mask_key(k) for k in keys) or 'none'})"
            )

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._keys)

    # ── usage ─────────────────────────────────────────────────────────

    def current(self) -> str:
        """Next healthy key (round-robin), or '' when the pool is empty.

        If every key is cooling down, the one whose cooldown ends soonest
        is returned — a degraded key beats no key at all.
        """
        with self._lock:
            if not self._keys:
                return ""
            now = time.time()
            n = len(self._keys)
            for i in range(n):
                key = self._keys[(self._idx + i) % n]
                if self._bad.get(key, 0) <= now:
                    self._idx = (self._idx + i + 1) % n
                    return key
            soonest = min(self._keys, key=lambda k: self._bad.get(k, 0))
            return soonest

    def mark_bad(
        self,
        key: str,
        reason: str = "auth",
        cooldown_sec: float | None = None,
    ):
        """Put a key on cooldown after Deepgram rejected it."""
        if cooldown_sec is None:
            cooldown_sec = (
                self.QUOTA_COOLDOWN_SEC if reason == "quota"
                else self.AUTH_COOLDOWN_SEC
            )
        with self._lock:
            if key not in self._keys:
                return
            self._bad[key] = time.time() + cooldown_sec
            left = sum(
                1 for k in self._keys if self._bad.get(k, 0) <= time.time()
            )
        logger.warning(
            f"Deepgram key {mask_key(key)} rejected ({reason}) — "
            f"cooldown {cooldown_sec:.0f}s, {left}/{len(self._keys)} "
            f"key(s) still healthy"
        )

    def mark_good(self, key: str):
        with self._lock:
            self._bad.pop(key, None)

    # ── introspection ─────────────────────────────────────────────────

    def status(self) -> list[dict]:
        """Per-key health for dashboards / the bot settings screen."""
        now = time.time()
        with self._lock:
            return [
                {
                    "key": mask_key(k),
                    "ok": self._bad.get(k, 0) <= now,
                    "cooldown_left": max(0, int(self._bad.get(k, 0) - now)),
                }
                for k in self._keys
            ]


def classify_http_status(status: int) -> str | None:
    """Map an HTTP status to a cooldown reason ('auth'/'quota') or None."""
    if status in (401, 403):
        return "auth"
    if status in (402, 429):
        return "quota"
    return None


def check_balance(api_key: str, timeout: int = 10) -> dict:
    """Live balance for one Deepgram key via the Management API.

    GET /v1/projects (takes the first project) then GET /v1/balance/<id>.
    Returns a dict:
        ok=True   -> {ok, project, balance, currency}
        ok=False  -> {ok, http?, reason?, error, project?}
    The pool's cooldown state is NOT touched here — this is a read-only
    probe for dashboards, so it can run for any key at any time.

    NOTE: scoped (member) keys cannot read the management API at all — both
    calls 403 — yet they can be perfectly usable for Listen/Speak. A 403
    here is 'management API inaccessible', NOT 'key dead'; pair it with
    probe_listen() for the real verdict.
    """
    import requests

    import config as _cfg
    rest_base = _cfg.dg_rest_base()
    headers = {
        "Authorization": f"Token {api_key}",
        "Content-Type": "application/json",
    }
    try:
        r = requests.get(
            f"{rest_base}/v1/projects",
            headers=headers, timeout=timeout,
        )
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if r.status_code != 200:
        return {
            "ok": False, "http": r.status_code,
            "reason": classify_http_status(r.status_code) or "error",
            "error": r.text[:200],
        }
    try:
        projects = (r.json().get("projects") or [])
        proj = projects[0]
        pid = proj.get("project_id")
        name = proj.get("name", "")
        if not pid:
            raise ValueError("no project_id")
    except Exception as e:
        return {"ok": False, "error": f"bad projects payload: {e}"}

    try:
        b = requests.get(
            f"{rest_base}/v1/balance/{pid}",
            headers=headers, timeout=timeout,
        )
    except Exception as e:
        return {"ok": False, "project": name, "error": f"{type(e).__name__}: {e}"}
    if b.status_code != 200:
        return {
            "ok": False, "project": name, "http": b.status_code,
            "reason": classify_http_status(b.status_code) or "error",
            "error": b.text[:200],
        }
    try:
        balances = (b.json().get("balances") or [])
        entry = balances[0]
        return {
            "ok": True, "project": name,
            "balance": entry.get("balance"),
            "currency": entry.get("unit", "usd"),
        }
    except Exception as e:
        return {"ok": False, "project": name, "error": f"bad balance payload: {e}"}


def looks_like_auth_error(exc: BaseException) -> str | None:
    """Classify a websocket/connect exception as 'auth'/'quota'/None."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) or getattr(resp, "status", None)
    if status:
        reason = classify_http_status(int(status))
        if reason:
            return reason
    text = f"{type(exc).__name__}: {exc}".lower()
    if "401" in text or "403" in text or "unauthor" in text or "forbidden" in text \
            or "invalid credentials" in text or "invalid api key" in text:
        return "auth"
    if "402" in text or "429" in text or "quota" in text or "insufficient" in text \
            or "rate limit" in text or "out of credits" in text:
        return "quota"
    return None


_POOL: DGKeyPool | None = None
_POOL_LOCK = threading.Lock()


def get_pool() -> DGKeyPool:
    """Process-wide pool, seeded from config on first use."""
    global _POOL
    if _POOL is not None:
        return _POOL
    with _POOL_LOCK:
        if _POOL is None:
            import config

            keys = list(getattr(config, "DEEPGRAM_API_KEYS", None) or [])
            if not keys:
                single = getattr(config, "DEEPGRAM_API_KEY", "")
                keys = [single] if single else []
            _POOL = DGKeyPool(keys)
    return _POOL


async def probe_listen(api_key: str, timeout: int = 10) -> dict:
    """Real usability check: open a websocket to the Listen endpoint.

    This is exactly what the agents' STT does, so its verdict answers the
    question that actually matters — can this key transcribe? Scoped keys
    that fail check_balance() with 403 can still pass here.
    Returns {ok: True} or {ok: False, http?, reason?, error}.
    """
    from websockets.asyncio.client import connect as _ws_connect

    import config as _cfg
    url = (
        f"{_cfg.dg_ws_base()}/v1/listen"
        "?model=nova-2&encoding=linear16&sample_rate=24000&channels=1"
    )
    headers = {"Authorization": f"Token {api_key}"}
    try:
        async with _ws_connect(
            url,
            additional_headers=headers,
            open_timeout=timeout,
            ping_interval=None,
            close_timeout=3,
        ):
            return {"ok": True}
    except Exception as e:
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None) or getattr(resp, "status", None)
        reason = classify_http_status(int(status)) if status else None
        return {
            "ok": False, "http": status, "reason": reason,
            "error": f"{type(e).__name__}: {e}",
        }
