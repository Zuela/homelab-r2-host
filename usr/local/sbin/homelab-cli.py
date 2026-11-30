#!/usr/bin/env python3
"""homelab-cli: HTTP + WebSocket daemon on r2 for the homelab agent surface.

Routes
------
- POST /pct/exec                 body {
                                       "vmid": <int>,
                                       "cmd":  [<argv tokens...>],
                                       "timeout_s": <int, default 5>,
                                     }
                                   returns {
                                     "vmid", "argv", "rc", "stdout", "stderr",
                                     "elapsed_ms", "conn_id",
                                   }

- WS   /ws/pct-exec-stream/{vmid}  query params:
                                       unit=<systemd unit>   # journalctl -fu (only)
                                       lines=<int, default 200>
                                       idletimeout_s=<int, default 600>
                                     streams JSON frames:
                                       {"ts": ISO8601, "line": "<text>"}

- GET  /health                   returns {"ok": true, "uptime_s": ..., "version": ...}

Auth
----
HMAC over a canonical string `verb|path|sorted_query|body_sha256|ts` with the
shared secret at /root/.creds/homelab-cli-secret (KEY=VALUE format, with
`HOMELAB_CLI_SECRET=<value>`). Headers:
    X-Homelab-Signature-256: sha256=<hex>
    X-Homelab-Ts:           <unix-seconds>

ts is rejected if older than HOMELAB_CLI_TS_WINDOW_S (default 60s).

Audit
-----
Every accepted request appends one JSON object to /var/log/homelab-cli.jsonl.

Constraints
-----------
* Bind to the explicit HOMELAB_CLI_BIND_HOSTS list; never 0.0.0.0.
* Tokio-style single-reactor aiohttp; runs as root via systemd.
* Exact argv templates only (MIG-015, 2026-11-30); commands run without a shell.
  Rejected calls are audited with result "rejected".
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from aiohttp import web

LOG_PATH = Path("/var/log/homelab-cli.jsonl")
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# Defaults overridable via env.
SECRET_PATH = Path(os.environ.get("HOMELAB_CLI_SECRET_PATH", "/root/.creds/homelab-cli-secret"))
TS_WINDOW_S = int(os.environ.get("HOMELAB_CLI_TS_WINDOW_S", "60"))
BIND_HOSTS = [h.strip() for h in os.environ.get("HOMELAB_CLI_BIND_HOSTS", "192.168.5.11").split(",") if h.strip()]

# MIG-015 (2026-11-30, Dan approved): exact argv templates for the command shapes
# callers actually use (homelab-cli.jsonl audit, last 2,000 lines). Anything else is
# rejected and audited. Commands are exec'd as argv, never through a shell.
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,63}$")
INBOUND = "/var/log/mcp-bridge/inbound.jsonl"
VMID_MIN, VMID_MAX = 200, 299
MAX_LINES = 500

def _match_template(vmid: int, argv) -> tuple[bool, str]:
    if not isinstance(argv, list) or not argv or not all(isinstance(t, str) for t in argv):
        return False, "cmd must be a non-empty list of strings"
    if not (VMID_MIN <= vmid <= VMID_MAX):
        return False, f"vmid outside {VMID_MIN}-{VMID_MAX}"
    if vmid == 216 and argv == ["wc", "-l", INBOUND]:
        return True, "ok"
    if (vmid == 216 and len(argv) == 4 and argv[:2] == ["tail", "-n"]
            and argv[2].isdigit() and 1 <= int(argv[2]) <= MAX_LINES and argv[3] == INBOUND):
        return True, "ok"
    if len(argv) == 3 and argv[:2] == ["systemctl", "is-active"] and UNIT_RE.match(argv[2]):
        return True, "ok"
    return False, "cmd does not match an allowed template"

MAX_FRAME_BYTES = 64 * 1024
DEFAULT_TIMEOUT_S = 5
MAX_TIMEOUT_S = 30
MAX_STDOUT_BYTES = 64 * 1024 * 1024

@dataclass
class Audit:
    path: Path = LOG_PATH
    seq: int = 0

def _read_secret() -> bytes:
    text = SECRET_PATH.read_text().strip()
    if "=" in text:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("HOMELAB_CLI_SECRET="):
                return line.split("=", 1)[1].encode("utf-8")
    return text.encode("utf-8")

def _canonical(verb: str, path: str, query: dict[str, str], body_sha256: str, ts: str) -> bytes:
    qs = "&".join(f"{k}={v}" for k, v in sorted(query.items()))
    return f"{verb}|{path}|{qs}|{body_sha256}|{ts}".encode("utf-8")

def _verify(verb: str, path: str, query: dict[str, str], body: bytes, signature: str, ts_str: str) -> tuple[bool, str]:
    secret = _read_secret()
    try:
        ts = int(ts_str)
    except ValueError:
        return False, "bad ts"
    if abs(time.time() - ts) > TS_WINDOW_S:
        return False, "stale ts"
    body_sha = hashlib.sha256(body).hexdigest()
    msg = _canonical(verb, path, query, body_sha, str(ts))
    expected = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    provided = signature.split("=", 1)[1] if signature.startswith("sha256=") else signature
    return hmac.compare_digest(expected, provided), ("ok" if provided == expected else "hmac mismatch")

def _resolve_ips(raw_hosts: list[str]) -> list[str]:
    resolved = []
    for h in raw_hosts:
        try:
            infolist = socket.getaddrinfo(h, 9000, type=socket.SOCK_STREAM)
            for fam, _, _, _, sockaddr in infolist:
                resolved.append(sockaddr[0])
        except socket.gaierror:
            pass
    return sorted(set(resolved))

@dataclass
class ServerState:
    started_at: float = field(default_factory=time.time)
    secret: bytes = b""
    bound_ips: list[str] = field(default_factory=list)

STATE = ServerState()

def _audit(record: dict) -> None:
    record["seq"] = STATE.started_at and None  # filled below
    record["ts_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    STATE  # noqa
    try:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")
    except Exception as exc:
        logging.error("audit write failed: %s", exc)

def _check_hmac(request: web.Request) -> tuple[bool, str]:
    sig = request.headers.get("X-Homelab-Signature-256", "")
    ts = request.headers.get("X-Homelab-Ts", "")
    body = request.body or b""
    body_sha = hashlib.sha256(body).hexdigest()
    msg = _canonical(request.method, request.path, dict(request.query), body_sha, str(ts))
    expected = hmac.new(STATE.secret, msg, hashlib.sha256).hexdigest()
    provided = sig.split("=", 1)[1] if sig.startswith("sha256=") else sig
    try:
        ts_i = int(ts)
    except ValueError:
        return False, "ts not int"
    if abs(time.time() - ts_i) > TS_WINDOW_S:
        return False, "stale"
    if not hmac.compare_digest(expected, provided):
        return False, "hmac mismatch"
    return True, "ok"

@web.middleware
async def hmac_gate(request: web.Request, handler):
    if request.path == "/health":
        return await handler(request)
    body = b""
    async for chunk in request.content.iter_chunked(MAX_FRAME_BYTES):
        body += chunk
    request._cached_body = body
    sig = request.headers.get("X-Homelab-Signature-256", "")
    ts = request.headers.get("X-Homelab-Ts", "")
    body_sha = hashlib.sha256(body).hexdigest()
    msg = _canonical(request.method, request.path, dict(request.query), body_sha, str(ts))
    exp = hmac.new(STATE.secret, msg, hashlib.sha256).hexdigest()
    prov = sig.split("=", 1)[1] if sig.startswith("sha256=") else sig
    try:
        ts_i = int(ts)
    except ValueError:
        return web.json_response({"ok": False, "reason": "ts not int"}, status=401)
    if abs(time.time() - ts_i) > TS_WINDOW_S:
        return web.json_response({"ok": False, "reason": "stale ts"}, status=401)
    if not hmac.compare_digest(exp, prov):
        return web.json_response({"ok": False, "reason": "hmac mismatch"}, status=401)
    return await handler(request)

async def post_pct_exec(request: web.Request) -> web.Response:
    body = getattr(request, "_cached_body", b"") or await request.read()
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return web.json_response({"ok": False, "reason": "bad json"}, status=400)
    vmid = data.get("vmid") if isinstance(data, dict) else None
    cmd = data.get("cmd") if isinstance(data, dict) else None
    try:
        timeout_s = int(data.get("timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S
    if not isinstance(vmid, int) or isinstance(vmid, bool) or vmid <= 0:
        _audit({"conn_id": "http", "vmid": vmid, "cmd": cmd, "result": "rejected", "reason": "vmid required (int > 0)", "peer": request.remote})
        return web.json_response({"ok": False, "reason": "vmid required (int > 0)"}, status=400)
    ok, why = _match_template(vmid, cmd)
    if not ok:
        _audit({"conn_id": "http", "vmid": vmid, "cmd": cmd, "result": "rejected", "reason": why, "peer": request.remote})
        return web.json_response({"ok": False, "reason": why}, status=403)
    timeout_s = max(1, min(timeout_s, MAX_TIMEOUT_S))
    started = time.time()
    import uuid
    conn_id = uuid.uuid4().hex[:8]
    argv = ["pct", "exec", str(vmid), "--"] + cmd
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            _audit({"conn_id": conn_id, "vmid": vmid, "cmd": cmd, "rc": -1, "elapsed_ms": int((time.time()-started)*1000), "result": "timeout"})
            return web.json_response({"ok": False, "conn_id": conn_id, "reason": "timeout"}, status=504)
        stdout_b = stdout_b[:MAX_STDOUT_BYTES]
        stderr_b = stderr_b[:MAX_STDOUT_BYTES]
        rc = proc.returncode
    except FileNotFoundError:
        return web.json_response({"ok": False, "reason": "pct not on PATH"}, status=500)
    elapsed_ms = int((time.time() - started) * 1000)
    _audit({"conn_id": conn_id, "vmid": vmid, "cmd": cmd, "rc": rc, "elapsed_ms": elapsed_ms, "bytes_out": len(stdout_b)})
    return web.json_response({
        "ok": True,
        "conn_id": conn_id,
        "vmid": vmid,
        "argv": cmd,
        "rc": rc,
        "stdout": stdout_b.decode("utf-8", errors="replace"),
        "stderr": stderr_b.decode("utf-8", errors="replace"),
        "elapsed_ms": elapsed_ms,
    })

async def get_health(_request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True, "version": "1.0", "uptime_s": int(time.time() - STATE.started_at),
    })

class ws_pct_stream:
    def __init__(self):
        pass
    async def __call__(self, request: web.Request) -> web.WebSocketResponse:
        # HMAC already validated by middleware.
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_FRAME_BYTES)
        await ws.prepare(request)
        # Authoritative vmid from URL path, not query.
        parts = request.path.split("/")
        try:
            vmid = int(parts[-1])
        except (IndexError, ValueError):
            await ws.send_json({"error": "bad vm id"})
            await ws.close()
            return ws
        q = dict(request.query)
        unit = q.get("unit") if isinstance(q.get("unit"), str) else None
        try:
            lines = max(1, min(int(q.get("lines", 200)), MAX_LINES))
            idletimeout = max(1, min(int(q.get("idletimeout_s", 600)), 3600))
        except (TypeError, ValueError):
            lines, idletimeout = None, None
        why = ""
        if lines is None:
            why = "lines and idletimeout_s must be integers"
        elif not unit or not UNIT_RE.match(unit):
            why = "unit required and must match UNIT_RE"
        elif not (VMID_MIN <= vmid <= VMID_MAX):
            why = f"vmid outside {VMID_MIN}-{VMID_MAX}"
        if why:
            _audit({"conn_id": "ws-stream", "vmid": vmid, "unit": unit, "result": "rejected", "reason": why, "peer": request.remote})
            await ws.send_json({"error": why})
            await ws.close()
            return ws

        cmd = ["pct", "exec", str(vmid), "--", "journalctl", "-u", unit, "-f", "--no-pager", "-n", str(lines)]
        _audit({"conn_id": "ws-stream", "vmid": vmid, "cmd": cmd, "result": "stream-open"})
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        loop_started = time.time()
        try:
            while True:
                if time.time() - loop_started > idletimeout:
                    await ws.send_json({"ts_utc": _nowiso(), "line": "[idle-timeout, closing]\n"})
                    break
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
                if not line:
                    if proc.returncode is not None:
                        break
                    continue
                await ws.send_json({"ts_utc": _nowiso(), "line": line.decode("utf-8", errors="replace").rstrip("\n")})
        except asyncio.TimeoutError:
            pass
        finally:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            await ws.close()
        return ws

def _nowiso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def build_app() -> web.Application:
    app = web.Application(middlewares=[hmac_gate], client_max_size=MAX_FRAME_BYTES)
    app.router.add_post("/pct/exec", post_pct_exec)
    app.router.add_get("/health", get_health)
    app.router.add_get("/ws/pct-exec-stream/{vmid}", ws_pct_stream())
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--host", type=str, default="")  # empty: bind HOMELAB_CLI_BIND_HOSTS
    args = parser.parse_args()
    STATE.secret = _read_secret()

    ips = _resolve_ips(BIND_HOSTS)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bind = [args.host] if args.host else ips
    if not bind:
        sys.exit("homelab-cli: no bind address resolved from HOMELAB_CLI_BIND_HOSTS; refusing to bind 0.0.0.0")
    STATE.bound_ips = bind
    logging.info("homelab-cli listening on %s port %d", bind, args.port)
    web.run_app(build_app(), host=bind, port=args.port, access_log=None, print=lambda *_: None)


if __name__ == "__main__":
    main()
