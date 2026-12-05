#!/usr/bin/env python3
"""lab-fix-matrixd: Dan's 👍 on a fix offer in #homelab-alerts runs that allow-listed action (ops/LAB-FIX.md, 2026-12-04).

Rules: only @daniel counts; the offer must be in the r2 ledger (written only by lab-notify); one run per offer; 30 min expiry;
!pause / !resume / !fixes from Dan. Questions in an alert thread get a read-only answer from the local model with no tools.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path[:0] = ["/usr/local/sbin", "/usr/local/lib/lab-fix"]
import lab_fix  # noqa: E402
from matrix_client_simple import MatrixClient, _req  # noqa: E402

DAN = os.environ.get("LAB_FIX_APPROVER", "@daniel:matrix.leonbasu.lan")
ROOM = os.environ.get("LAB_FIX_ROOM") or json.load(open("/root/.creds/matrix-namespace-rooms.json"))["homelab_alerts_room_id"]
SINCE = lab_fix.STATE / "sync-token"
OLLAMA = os.environ.get("LAB_FIX_OLLAMA", "http://192.168.4.35:11434")
MODEL = os.environ.get("LAB_FIX_MODEL", "gpt-oss:20b")
OPS = Path("/tank/studio-homelab")
APPROVE = {"👍", "✅", "+1", "thumbsup"}
DENY = {"👎", "❌", "-1", "thumbsdown"}
SYSTEM = (
    "You answer Dan's questions about one homelab alert in Matrix. You cannot run anything and have no tools: "
    "never say you ran, fixed, restarted or changed something. Use only the alert, log lines and docs given. "
    "If they do not answer the question, say so and suggest a Claude thread. If a fix is offered, the only way to run it "
    "is Dan reacting 👍 on the alert message. Plain short sentences, no em dashes, under 120 words."
)


def key_of(k: str) -> str:
    return (k or "").replace("️", "").replace("\U0001f3fb", "").strip()


def et_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M %Z")


def log_decision(line: str) -> None:
    """Append one line to DECISIONS.md and commit just that file (AGENTS rule: log changes and commit)."""
    with (OPS / "ops/DECISIONS.md").open("a") as f:
        f.write(line + "\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "lab-fix", "GIT_AUTHOR_EMAIL": "lab-fix@r2", "GIT_COMMITTER_NAME": "lab-fix", "GIT_COMMITTER_EMAIL": "lab-fix@r2"}
    subprocess.run(["git", "-C", str(OPS), "commit", "-q", "-m", "lab-fix: " + line[2:80], "--", "ops/DECISIONS.md"], env=env, capture_output=True)


class Daemon:
    def __init__(self) -> None:
        self.c = MatrixClient()
        self.c.ensure_token()
        self.me = self.c.whoami().get("user_id")

    def say(self, text: str, root: str | None = None) -> None:
        try:
            self.c.send_text(ROOM, text, thread_root=root)
        except Exception as e:
            print(f"send_error:{e}", flush=True)

    # ---- approvals -------------------------------------------------------------------------------------------------
    def on_reaction(self, sender: str, key: str, target: str) -> None:
        k = key_of(key)
        if k not in APPROVE and k not in DENY:
            return
        offer = lab_fix.load_offer(target)
        if not offer or not offer.get("action"):
            return  # not a fix offer: some other message, ignore quietly
        if sender != DAN:
            lab_fix.audit(event="reaction_ignored", sender=sender, offer=target)
            return
        action = offer["action"]
        if offer.get("state") != "open":
            self.say(f"`{action}` was already {offer.get('state')} for this alert. Nothing changed.", target)
            return
        if k in DENY:
            lab_fix.update_offer(target, state="skipped")
            lab_fix.audit(event="skipped", action=action, offer=target, by=sender)
            self.say(f"Skipped `{action}`. Nothing changed.", target)
            return
        if time.time() > offer["expires"]:
            lab_fix.update_offer(target, state="expired")
            self.say(f"This offer expired at {time.strftime('%H:%M', time.localtime(offer['expires']))}. Nothing ran. Run `lab-fix offer {action}` on r2 for a fresh one, or wait for the next alert.", target)
            return
        if lab_fix.PAUSED.exists():
            self.say("Fixes are paused (!resume to allow). Nothing ran.", target)
            return
        lab_fix.update_offer(target, state="running", approved_by=sender, approved_at=time.time())
        lab_fix.audit(event="approved", action=action, offer=target, by=sender)
        self.say(f"Running `{action}`...", target)
        ok, check, out = lab_fix.run(action)
        lab_fix.update_offer(target, state="done" if ok else "failed", result=check)
        lab_fix.audit(event="ran", action=action, offer=target, ok=ok, check=check)
        if ok:
            self.say(f"✅ `{action}` worked: {check}.", target)
        else:
            self.say(f"❌ `{action}` did not fix it: {check}. No retry. This needs a Claude thread.\n{out}", target)
        log_decision(f"- {time.strftime('%Y-%m-%d')}: lab-fix ran `{action}` from Matrix (Dan's 👍 on \"{offer['title']}\", {et_now()}). "
                     f"Result: {'fixed' if ok else 'still failing'}, {check}. Audit /var/log/lab-fix.jsonl.")

    # ---- commands and questions -----------------------------------------------------------------------------------
    def on_message(self, sender: str, body: str, root: str | None) -> None:
        if sender != DAN:
            return
        cmd = body.strip().lower()
        if cmd in ("!pause", "!resume", "!fixes"):
            if cmd == "!pause":
                lab_fix.PAUSED.touch()
                lab_fix.audit(event="paused", by=sender)
            elif cmd == "!resume":
                lab_fix.PAUSED.unlink(missing_ok=True)
                lab_fix.audit(event="resumed", by=sender)
            state = "paused" if lab_fix.PAUSED.exists() else "on"
            self.say(f"Fixes are {state}. Allow-listed: {', '.join(f'`{a}`' for a in lab_fix.ACTIONS)}.", root)
            return
        if root and not cmd.startswith("!"):
            offer = lab_fix.load_offer(root)
            if offer:
                self.answer(root, offer, body.strip())

    def answer(self, root: str, offer: dict, question: str) -> None:
        action = offer.get("action")
        ctx = [f"Alert:\n{offer['body'][:4000]}"]
        if action:
            a = lab_fix.ACTIONS[action]
            ctx.append(f"Offered fix `{action}`: {a['what']} State: {offer.get('state')}.")
            ctx.append(f"Fresh log tail:\n{lab_fix.log_tail(action, 30)}")
            job = Path(a["log"]).stem
            rows = [ln for ln in (OPS / "ops/ARCHITECTURE.md").read_text().splitlines() if job in ln][:3]
            if rows:
                ctx.append("ARCHITECTURE.md:\n" + "\n".join(rows))
        doc = OPS / "ops/LAB-FIX.md"
        if doc.exists():
            ctx.append("LAB-FIX.md:\n" + doc.read_text()[:3000])
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n\n".join(ctx)}]
        for q, a_ in offer.get("qa", [])[-4:]:
            msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": a_}]
        msgs.append({"role": "user", "content": question})
        try:
            req = urllib.request.Request(f"{OLLAMA}/api/chat", data=json.dumps({"model": MODEL, "messages": msgs, "stream": False}).encode(),
                                         headers={"Content-Type": "application/json"})
            reply = json.load(urllib.request.urlopen(req, timeout=240))["message"]["content"].strip()
            reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip() or "(no answer)"
        except Exception as e:
            self.say(f"The local model did not answer ({str(e)[:100]}). The GPU may be in gen mode; try again later or ask in a Claude thread.", root)
            return
        self.say(reply, root)
        lab_fix.update_offer(root, qa=(offer.get("qa", []) + [[question, reply]])[-8:])
        lab_fix.audit(event="answered", offer=root)

    # ---- loop ------------------------------------------------------------------------------------------------------
    def sync(self, since: str | None, timeout_ms: int) -> dict:
        flt = json.dumps({"room": {"rooms": [ROOM], "timeline": {"limit": 50}, "state": {"lazy_load_members": True},
                                   "ephemeral": {"types": []}, "account_data": {"types": []}},
                          "presence": {"types": []}, "account_data": {"types": []}})
        q = f"timeout={timeout_ms}&filter={urllib.parse.quote(flt)}" + (f"&since={urllib.parse.quote(since)}" if since else "")
        return _req("GET", f"{self.c.url}/_matrix/client/v3/sync?{q}", token=self.c.token, timeout=timeout_ms // 1000 + 30)

    def main(self) -> int:
        lab_fix.STATE.mkdir(parents=True, exist_ok=True)
        since = SINCE.read_text().strip() if SINCE.exists() else None
        if not since:  # first start: skip history so old reactions never replay
            since = self.sync(None, 0).get("next_batch")
        print(f"lab-fix-matrixd me={self.me} room={ROOM} approver={DAN}", flush=True)
        while True:
            try:
                data = self.sync(since, 30000)
                since = data.get("next_batch") or since
                SINCE.write_text(since)
                evs = (((data.get("rooms") or {}).get("join") or {}).get(ROOM) or {}).get("timeline", {}).get("events", [])
                for ev in evs:
                    sender, content = ev.get("sender", ""), ev.get("content") or {}
                    if sender == self.me:
                        continue
                    rel = content.get("m.relates_to") or {}
                    try:
                        if ev.get("type") == "m.reaction" and rel.get("event_id"):
                            self.on_reaction(sender, rel.get("key", ""), rel["event_id"])
                        elif ev.get("type") == "m.room.message" and content.get("msgtype") == "m.text":
                            root = rel.get("event_id") if rel.get("rel_type") == "m.thread" else None
                            self.on_message(sender, content.get("body", ""), root)
                    except Exception as e:
                        print(f"event_error:{e}", flush=True)
                        lab_fix.audit(event="error", err=str(e)[:300])
            except Exception as e:
                print(f"sync_error:{e}", flush=True)
                time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(Daemon().main())
