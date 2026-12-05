#!/usr/bin/env python3
"""Deepgram connectivity probe — run this ON THE AGENT SERVER.

Deepgram's api.deepgram.com is geo-DNS routed to regional PoPs
(api.va1 / api-alt.sac1 / api-alt.md1 …). From some datacenters the route
to the pinned PoP is lossy, and every fresh TLS handshake becomes a
lottery: SYN drops, 20s retransmit stalls, wss open timeouts. That is what
the fleet's STT connect failures and hung TTS posts look like.

This tool measures, for one endpoint host:
  - DNS resolution
  - TCP/TLS/GET timing and success rate over N tries (REST /v1/projects)
  - wss Listen open + first-message (Metadata) timing over N tries
  - TTS /v1/speak POST timing

Usage:
    python tools/dg_probe.py                     # probe configured DG_API_HOST
    python tools/dg_probe.py --host api-alt.md1.deepgram.com
    python tools/dg_probe.py --compare           # probe all known PoPs
    python tools/dg_probe.py --tries 12 --ws-tries 4 --key <dg_key>

Pick the host with the best REST+wss success rate, then set it remotely
(bot ⚙️ Settings → DG_API_HOST) or as DG_API_HOST in the agent's .env.
"""
import argparse
import asyncio
import json
import socket
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402


def _mask(key: str) -> str:
    return f"{key[:6]}…{key[-2:]}" if len(key) > 8 else key


def resolve_ips(host: str) -> list:
    try:
        infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        return sorted({i[4][0] for i in infos})
    except Exception as e:
        print(f"  DNS resolve FAILED: {e}")
        return []


def rest_probe(host: str, key: str, path: str, body: bytes | None,
               content_type: str, tries: int, timeout: float) -> dict:
    """Raw-socket HTTPS probe: separate TCP/TLS/TTFB/total timings."""
    results = []
    ctx = ssl.create_default_context()
    for i in range(tries):
        row = {"ok": False, "tcp": None, "tls": None, "ttfb": None, "total": None,
               "status": None, "err": None}
        t0 = time.time()
        try:
            sock = socket.create_connection((host, 443), timeout=timeout)
            row["tcp"] = time.time() - t0
            t1 = time.time()
            ssock = ctx.wrap_socket(sock, server_hostname=host)
            row["tls"] = time.time() - t1
            req = [f"{'POST' if body is not None else 'GET'} {path} HTTP/1.1",
                   f"Host: {host}",
                   f"Authorization: Token {key}",
                   "Connection: close"]
            if content_type:
                req.append(f"Content-Type: {content_type}")
            if body is not None:
                req.append(f"Content-Length: {len(body)}")
            head = "\r\n".join(req) + "\r\n\r\n"
            t2 = time.time()
            ssock.sendall(head.encode() + (body or b""))
            buf = b""
            ssock.settimeout(timeout)
            while True:
                try:
                    chunk = ssock.recv(65536)
                except (socket.timeout, TimeoutError):
                    break
                if not chunk:
                    break
                buf += chunk
                if row["ttfb"] is None and buf:
                    row["ttfb"] = time.time() - t2
            row["total"] = time.time() - t0
            if buf.startswith(b"HTTP/"):
                try:
                    row["status"] = int(buf.split(b" ", 2)[1])
                except Exception:
                    pass
            row["ok"] = row["status"] == 200
            ssock.close()
        except Exception as e:
            row["total"] = time.time() - t0
            row["err"] = f"{type(e).__name__}: {e}"
        results.append(row)
    ok = sum(1 for r in results if r["ok"])
    return {"ok": ok, "tries": tries, "rows": results}


def _fmt_secs(v) -> str:
    return f"{v:.2f}s" if v is not None else "—"


def print_rest_summary(label: str, res: dict) -> None:
    rows = res["rows"]
    ok_rows = [r for r in rows if r["ok"]]
    tls_ok = [r["tls"] for r in ok_rows if r["tls"] is not None]
    tot_ok = [r["total"] for r in ok_rows]
    print(f"  {label}: {res['ok']}/{res['tries']} ok", end="")
    if tls_ok:
        print(f" | tls {min(tls_ok):.2f}/{sum(tls_ok)/len(tls_ok):.2f}/{max(tls_ok):.2f}s"
              f" (min/avg/max)", end="")
    if tot_ok:
        print(f" | total avg {sum(tot_ok)/len(tot_ok):.2f}s", end="")
    print()
    for i, r in enumerate(rows):
        if not r["ok"]:
            print(f"    [{i+1}] FAIL tcp={_fmt_secs(r['tcp'])} tls={_fmt_secs(r['tls'])}"
                  f" status={r['status']} {r['err'] or 'no response'}"
                  f" (total {_fmt_secs(r['total'])})")


async def ws_probe(host: str, key: str, tries: int, timeout: float) -> dict:
    from websockets.asyncio.client import connect
    url = (f"wss://{host}/v1/listen?model={config.DG_LISTEN_MODEL}"
           f"&encoding=linear16&sample_rate=24000&channels=1")
    rows = []
    for i in range(tries):
        row = {"ok": False, "open": None, "meta": None, "err": None}
        t0 = time.time()
        try:
            async with connect(
                url,
                additional_headers={"Authorization": f"Token {key}"},
                open_timeout=timeout, ping_interval=None, close_timeout=3,
            ) as ws:
                row["open"] = time.time() - t0
                row["ok"] = True
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=15)
                    row["meta"] = time.time() - t0
                    if '"Metadata"' not in str(msg)[:200]:
                        row["err"] = f"unexpected first msg: {str(msg)[:80]}"
                except Exception as e:
                    row["err"] = f"no Metadata in 15s ({type(e).__name__})"
        except Exception as e:
            row["err"] = f"{type(e).__name__}: {e}"
        rows.append(row)
        if i + 1 < tries:
            await asyncio.sleep(0.5)
    ok = sum(1 for r in rows if r["ok"])
    meta = sum(1 for r in rows if r["meta"] is not None)
    return {"ok": ok, "meta": meta, "tries": tries, "rows": rows}


def print_ws_summary(res: dict) -> None:
    opens = [r["open"] for r in res["rows"] if r["open"] is not None]
    metas = [r["meta"] for r in res["rows"] if r["meta"] is not None]
    print(f"  wss listen: {res['ok']}/{res['tries']} open, "
          f"{res['meta']}/{res['tries']} Metadata", end="")
    if opens:
        print(f" | open {min(opens):.2f}/{sum(opens)/len(opens):.2f}/{max(opens):.2f}s"
              f" (min/avg/max)", end="")
    print()
    if metas:
        print(f"    Metadata min/avg/max: {min(metas):.2f}/"
              f"{sum(metas)/len(metas):.2f}/{max(metas):.2f}s")
    for i, r in enumerate(res["rows"]):
        if not r["ok"] or r["err"]:
            print(f"    [{i+1}] open={_fmt_secs(r['open'])} {r['err'] or ''}")


async def probe_host(host: str, key: str, tries: int, ws_tries: int,
                     timeout: float, skip_ws: bool) -> dict:
    print(f"\n== {host}")
    ips = resolve_ips(host)
    print(f"  DNS: {', '.join(ips) or 'FAILED'}")
    if not ips:
        return {"host": host, "dns": False}

    proj = rest_probe(host, key, "/v1/projects", None, "", tries, timeout)
    print_rest_summary("REST /v1/projects", proj)

    speak_text = b"Deepgram speak endpoint latency probe."
    speak = rest_probe(host, key,
                       "/v1/speak?model=aura-2-helena-en&encoding=linear16"
                       "&sample_rate=24000",
                       speak_text, "text/plain", max(2, tries // 2), timeout)
    print_rest_summary("REST /v1/speak    ", speak)

    ws = {"ok": 0, "meta": 0, "tries": 0, "rows": []}
    if not skip_ws:
        ws = await ws_probe(host, key, ws_tries, timeout)
        print_ws_summary(ws)

    return {"host": host, "dns": True,
            "rest_ok": proj["ok"], "rest_tries": proj["tries"],
            "speak_ok": speak["ok"], "speak_tries": speak["tries"],
            "ws_ok": ws["ok"], "ws_tries": ws["tries"], "ws_meta": ws["meta"]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=None,
                    help="endpoint host (default: configured DG_API_HOST)")
    ap.add_argument("--key", default=None,
                    help="Deepgram API key (default: first key from the pool)")
    ap.add_argument("--tries", type=int, default=8, help="REST tries per probe")
    ap.add_argument("--ws-tries", type=int, default=3, help="wss listen tries")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--no-ws", action="store_true", help="skip websocket probes")
    ap.add_argument("--compare", action="store_true",
                    help="probe all known Deepgram PoPs and rank them")
    args = ap.parse_args()

    key = args.key
    if not key:
        from infra.dg_keys import get_pool
        key = get_pool().current()
    if not key:
        print("No Deepgram key: pass --key or configure DEEPGRAM_API_KEYS")
        return 2
    print(f"Deepgram probe | key {_mask(key)} | tries={args.tries} "
          f"timeout={args.timeout}s")

    if args.compare:
        hosts = ["api.deepgram.com", "api.va1.deepgram.com",
                 "api-alt.md1.deepgram.com", "api-alt.sac1.deepgram.com"]
    else:
        hosts = [args.host or config.DG_API_HOST]

    summaries = []
    for host in hosts:
        summaries.append(asyncio.run(
            probe_host(host, key, args.tries, args.ws_tries,
                       args.timeout, args.no_ws)))

    print("\n== SUMMARY (host | DNS | REST | Speak | wss open | Metadata)")
    for s in summaries:
        if not s.get("dns"):
            print(f"  {s['host']}: DNS FAILED")
            continue
        print(f"  {s['host']}: ok | "
              f"{s['rest_ok']}/{s['rest_tries']} | "
              f"{s['speak_ok']}/{s['speak_tries']} | "
              f"{s['ws_ok']}/{s['ws_tries']} | {s['ws_meta']}/{s['ws_tries']}")
    best = [s for s in summaries if s.get("dns")]
    best.sort(key=lambda s: (s["ws_ok"] + s["rest_ok"], s["ws_meta"]),
              reverse=True)
    if len(best) > 1:
        print(f"\nBest endpoint from THIS host: {best[0]['host']}")
        print(f"Set it with: bot ⚙️ Settings → DG_API_HOST={best[0]['host']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
