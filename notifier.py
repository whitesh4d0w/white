#!/usr/bin/env python3
"""
notifier.py - Discord notifications (webhook from DISCORD_WEBHOOK_URL in .env or the environment).

The webhook URL is a secret: it is read only inside this process and never printed, logged or put in an
exception message. Every send is best effort - a Discord outage never breaks a bot cycle.

CLI (used by ops/agent/tools.sh):  venv/bin/python3 notifier.py "text"      (stdin also works: -)
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MAX_LEN = 1900  # Discord limit is 2000 characters per message
_SECRET_RX = re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+|AIza[0-9A-Za-z_\-]{20,}")


def _webhook_url() -> str | None:
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if url:
        return url.strip()
    env = BASE_DIR / ".env"
    try:
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("DISCORD_WEBHOOK_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def redact(text: str) -> str:
    """Mask webhook URLs and API keys that might sneak into a message (e.g. from a log line)."""
    return _SECRET_RX.sub("[skryto]", text or "")


def send(text: str, username: str = "GTA6 Shorts bot") -> bool:
    url = _webhook_url()
    if not url:
        print("   [Discord] DISCORD_WEBHOOK_URL neni nastaveny - notifikace preskocena.")
        return False
    body = redact(text).strip() or "(prazdna zprava)"
    chunks = [body[i:i + MAX_LEN] for i in range(0, len(body), MAX_LEN)][:4]
    ok = True
    for chunk in chunks:
        data = json.dumps({"content": chunk, "username": username,
                           "allowed_mentions": {"parse": []}}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "shorts-bot/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                ok = ok and 200 <= resp.status < 300
        except Exception as e:  # never include the URL: only the error type / HTTP code
            code = getattr(e, "code", "")
            print(f"   [Discord] odeslani selhalo ({type(e).__name__} {code}).")
            ok = False
    return ok


def notify_success(title: str, url: str, details: str = "") -> bool:
    return send(f"✅ **Nahrano:** {title}\n{url}" + (f"\n{details}" if details else ""))


def notify_failure(reason: str, details: str = "") -> bool:
    return send(f"❌ **Slot vynechan / chyba:** {reason}" + (f"\n{details}" if details else ""))


if __name__ == "__main__":
    msg = sys.stdin.read() if len(sys.argv) < 2 or sys.argv[1] == "-" else " ".join(sys.argv[1:])
    sys.exit(0 if send(msg, username="GTA6 bot - denni dohled") else 1)
