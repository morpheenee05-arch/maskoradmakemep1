"""
Google Voice SIP credential minting.

The web client (voice.google.com) mints per-session SIP credentials with a
cookie-authenticated POST to the voiceclient API:

    POST https://clients6.google.com/voice/v1/voiceclient/sipregisterinfo/get
         ?alt=protojson&key=AIzaSyDTYc1N4xiODyrQYK0Kl6g_y279LjYkrBg
    Authorization: SAPISIDHASH <ts>_<sha1> [SAPISID1PHASH ...] [SAPISID3PHASH ...]
    Content-Type: application/json+protobuf
    body: small protojson array (18 bytes in the wild)

SAPISIDHASH is the classic Google web auth scheme:
    sha1(f"{unix_ts} {SAPISID_cookie} {origin}")  — origin = https://voice.google.com
The 1P/3P variants are computed the same way from __Secure-1PAPISID /
__Secure-3PAPISID. SAPISID is readable from JS (not HttpOnly), so agents can
harvest it from their existing logged-in Chrome via `document.cookie`
(CDP Runtime.evaluate) — no profile decryption needed.
"""
from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from typing import Mapping, Optional

import requests

ORIGIN = "https://voice.google.com"
# SAPISIDHASH origin PROVEN by sniffing the live exchange (diagnose_auth_origin
# matched the browser's own hash): the hash input is the app origin
# voice.google.com, even though the XHR physically runs in the clients6
# proxy iframe (gapi computes auth in the parent page context).
AUTH_ORIGIN = "https://voice.google.com"
API_KEY = "AIzaSyDTYc1N4xiODyrQYK0Kl6g_y279LjYkrBg"
SIP_REGISTER_INFO_URL = (
    "https://clients6.google.com/voice/v1/voiceclient/sipregisterinfo/get"
    f"?alt=protojson&key={API_KEY}"
)
ACCOUNT_GET_URL = (
    "https://clients6.google.com/voice/v1/voiceclient/account/get"
    f"?alt=protojson&key={API_KEY}"
)
SMS_SEND_URL = (
    "https://clients6.google.com/voice/v1/voiceclient/api2thread/sendsms"
    f"?alt=protojson&key={API_KEY}"
)

# Body shape candidates for api2thread/sendsms. The exact pblite layout is
# not publicly documented; a live probe (/smstest) determines which one the
# current API accepts, and SMS_BODY_VARIANT pins the winner.
_SMS_TAIL = [None, None, None, None, None, None, []]
_SMS_VARIANTS = ("scalar_phone_tail", "scalar_phone", "scalar_phone_att",
                 "list_phone_tail", "list_phone", "list_phone_att",
                 "scalar_phone_tail9")
SMS_BODY_VARIANT = 0


def _sms_body(variant: int, phone: str, text: str) -> list:
    name = _SMS_VARIANTS[variant]
    head = [None, None, None, None]
    scalar = name.startswith("scalar")
    dst = phone if scalar else [phone]
    if name.endswith("_tail9"):
        return head + [dst, text, [], list(_SMS_TAIL), None]
    if name.endswith("_tail"):
        return head + [dst, text, [], list(_SMS_TAIL)]
    if name.endswith("_att"):
        return head + [dst, text, []]
    return head + [dst, text]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)

# Referer of the gapi proxy iframe, verbatim from the capture (the jsh/rs
# params are a gapi build signature, stable across sessions).
GAPI_PROXY_REFERER = (
    "https://clients6.google.com/static/proxy.html?usegapi=1&jsh="
    "m%3B%2F_%2Fscs%2Fabc-static%2F_%2Fjs%2Fk%3Dgapi.lb.ru.ugidtXzoa70.O"
    "%2Fd%3D1%2Frs%3DAHpOoo_i-BJ1j_21jC_eCMo7zBFsydVtkg%2Fm%3D__features__"
)

# Request body confirmed from full_capture.har: [3,"Lild6KesPh8l"] — field 1 is
# a client-type enum (3), field 2 the sipDeviceId: ONE 12-char token the web app
# mints per account (voice_module_set DI token) and reuses for every
# sipregisterinfo/get. Minting a fresh id per call/registration looks like a
# fleet of devices on one account and burns it — callers must pass a persisted
# per-account id (see SipPhoneClient._mint_creds).
def random_client_id() -> str:
    return "".join(
        random.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        for _ in range(12)
    )


def sip_register_info_body(client_id: Optional[str] = None) -> str:
    return json.dumps([3, client_id or random_client_id()], separators=(",", ":"))


class GVAuthError(Exception):
    pass


@dataclass
class SipCredentials:
    username: str
    password: str
    domain: str = "web.c.pbx.voice.sip.google.com"
    realm: str = "web.c.pbx.voice.sip.google.com"
    # display number / account identity if the API gives us one
    phone_number: str = ""
    expires_in: int = 3600
    raw: list = field(default_factory=list)
    minted_at: float = field(default_factory=time.time)

    @property
    def uri(self) -> str:
        return f"sip:{self.username}@{self.domain}"

    def stale(self, margin: int = 300) -> bool:
        return time.time() > self.minted_at + max(0, self.expires_in - margin)


def sapisid_hash(cookie_value: str, origin: str = AUTH_ORIGIN, ts: Optional[int] = None) -> str:
    ts = ts or int(time.time())
    digest = hashlib.sha1(f"{ts} {cookie_value} {origin}".encode()).hexdigest()
    return f"{ts}_{digest}"


class VoiceAPIClient:
    """Cookie-authenticated client for the voiceclient protojson API."""

    def __init__(self, cookies: Mapping[str, str], authuser: int = 0,
                 session: Optional[requests.Session] = None):
        self.cookies = dict(cookies)
        self.authuser = authuser
        self.session = session or requests.Session()

    @classmethod
    def from_cookie_header(cls, header: str, **kw) -> "VoiceAPIClient":
        cookies = {}
        for part in header.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                cookies[k.strip()] = v.strip()
        return cls(cookies, **kw)

    def _cookie_value(self, name: str) -> str:
        v = self.cookies.get(name)
        if isinstance(v, dict):
            return v.get("value", "")
        return v or ""

    def _authorization(self) -> str:
        parts = []
        for cookie_name, scheme in (
            ("SAPISID", "SAPISIDHASH"),
            ("__Secure-1PAPISID", "SAPISID1PHASH"),
            ("__Secure-3PAPISID", "SAPISID3PHASH"),
        ):
            value = self._cookie_value(cookie_name)
            if value:
                parts.append(f"{scheme} {sapisid_hash(value)}")
        if not parts:
            raise GVAuthError(
                "no SAPISID/__Secure-*PAPISID cookie present — cannot build "
                "Authorization header"
            )
        return " ".join(parts)

    def _headers(self) -> dict:
        # The web client calls this API through the gapi proxy iframe hosted
        # ON clients6.google.com, so Origin/Referer must match that host
        # (XD3 check: "Origin doesn't match Host" otherwise) while the app
        # origin (voice.google.com) travels in X-Origin/X-Referer. The
        # browser also sends the .google.com cookies — SAPISIDHASH alone is
        # not always enough for this endpoint.
        return {
            "Authorization": self._authorization(),
            "Cookie": self._cookie_header(),
            "Content-Type": "application/json+protobuf",
            "Accept": "*/*",
            # XD3 check: Origin must match the Host (clients6.google.com) —
            # proven by full_capture.har. The SAPISIDHASH input origin stays
            # voice.google.com (proven by the live sniff).
            "Origin": "https://clients6.google.com",
            "Referer": GAPI_PROXY_REFERER,
            "X-Origin": ORIGIN,
            "X-Referer": ORIGIN,
            "X-Goog-AuthUser": str(self.authuser),
            "X-Requested-With": "XMLHttpRequest",
            "X-JavaScript-User-Agent": "google-api-javascript-client/1.1.0",
            "X-Goog-Encode-Response-If-Executable": "base64",
            # Web frontend build signature — keep in sync with the live
            # client (web-frontend_20261104.07_p4 sends 1024675141).
            "X-Client-Version": "1024675141",
            "User-Agent": USER_AGENT,
        }

    def _cookie_header(self) -> str:
        """Cookies the browser would send to clients6.google.com.

        `self.cookies` may carry per-cookie domain info (CDP harvest) as
        {"NAME": {"value": ..., "domain": ...}} or plain name→value pairs
        (document.cookie harvest — assumed .google.com).
        """
        parts = []
        for name, val in self.cookies.items():
            if isinstance(val, dict):
                domain = (val.get("domain") or "").lstrip(".")
                value = val.get("value", "")
                if domain and not (
                        "clients6.google.com".endswith(domain)
                        or domain.endswith("clients6.google.com")):
                    continue
            else:
                value = val
            parts.append(f"{name}={value}")
        return "; ".join(parts)

    def _post(self, url: str, body: str) -> list:
        resp = self.session.post(
            url, data=body.encode(), headers=self._headers(), timeout=20,
        )
        if resp.status_code != 200:
            raise GVAuthError(f"{url} → HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except json.JSONDecodeError as e:
            raise GVAuthError(f"{url} → non-JSON response: {resp.text[:300]}") from e

    def get_sip_register_info(self, body: Optional[str] = None) -> SipCredentials:
        data = self._post(SIP_REGISTER_INFO_URL, body or sip_register_info_body())
        return parse_sip_credentials(data)

    def get_account(self, body: str = "[]") -> list:
        return self._post(ACCOUNT_GET_URL, body)

    def send_sms(self, phone: str, text: str) -> list:
        """Send one SMS from the account (web client's api2thread/sendsms).

        `phone` must be E.164 (+1...). Returns the protojson response —
        on success it carries the new thread/message ids. Raises GVAuthError
        on HTTP/auth failures; callers decide how loud that should be.
        """
        body = json.dumps(
            _sms_body(SMS_BODY_VARIANT, phone, text),
            separators=(",", ":"),
        )
        return self._post(SMS_SEND_URL, body)

    def send_sms_probe(self, phone: str, text: str):
        """Try every candidate body shape until one is accepted.

        Returns (variant_index, response). Raises the LAST GVAuthError if
        all shapes fail. Only the accepted shape actually sends — 400s send
        nothing — so the recipient gets at most one message.
        """
        last_err = None
        for i in range(len(_SMS_VARIANTS)):
            body = json.dumps(
                _sms_body(i, phone, text), separators=(",", ":"))
            try:
                return i, self._post(SMS_SEND_URL, body)
            except GVAuthError as e:
                last_err = e
                continue
        raise last_err or GVAuthError("all SMS body variants failed")


# ── response parsing ─────────────────────────────────────────────────────────

def _flatten_strings(node, out):
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _flatten_strings(item, out)
    elif isinstance(node, dict):
        for item in node.values():
            _flatten_strings(item, out)


def _looks_like_sip_username(s: str) -> bool:
    # capture: "AYpoY9vfVeuZt21oaZU6TdOvDyf2qU8YDPQbKxMQFmEjBsXKz3eOtYI="
    # long base64-ish token, url-safe-ish, ends with '=' or not
    if not (30 <= len(s) <= 80):
        return False
    alphabet = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_-")
    return all(c in alphabet for c in s)


def parse_sip_credentials(data) -> SipCredentials:
    """Extract username/password from the protojson response.

    Layout proven by the in-page sniff:
        [["1795207594", 287709000], null, null, ["<username>", "<password>"]]
    Field 4 (index 3) is [username, password]. Heuristic walk kept as a
    fallback in case Google rotates the shape.
    """
    try:
        pair = data[3]
        if isinstance(pair, (list, tuple)) and len(pair) >= 2 \
                and isinstance(pair[0], str) and isinstance(pair[1], str) \
                and _looks_like_sip_username(pair[0]):
            return SipCredentials(username=pair[0], password=pair[1], raw=data)
    except (TypeError, IndexError):
        pass

    strings: list[str] = []
    _flatten_strings(data, strings)

    username = next((s for s in strings if _looks_like_sip_username(s)), None)
    password = None
    if username:
        idx = strings.index(username)
        # password is expected near the username in the same message
        for s in strings[idx + 1:] + strings[:idx]:
            if s != username and not s.startswith("sip:") and len(s) >= 6 \
                    and "@" not in s and not s.startswith("http"):
                password = s
                break
    if not username or not password:
        raise GVAuthError(
            "could not parse SIP credentials from sipregisterinfo response; "
            f"strings found: {strings!r}"
        )
    return SipCredentials(username=username, password=password, raw=data)
