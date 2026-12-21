#!/usr/bin/env python3
"""
first_comment.py - posts ONE comment as the channel under each new Short, once it is public (cron: a few
minutes after the 19:00 and 00:30 publish times). The comment is the question from the video's own description
(written by the script model for the comments) + 👇, so viewers get a prompt to answer. Comments were 9 in 47k
views (Dec 2026); a creator comment on top invites replies.

YouTube's API cannot PIN a comment (only list / insert / update): pinning stays a manual tap in the app.

Needs token_comments.json (scope youtube.force-ssl) from auth_comments.py; without it the script only says so.
State: comments_state.json {video_id: comment_id} (not history.json: auto_bot may be writing that one).
  venv/bin/python3 first_comment.py            post where missing (videos <= 3 days old)
  venv/bin/python3 first_comment.py --dry      only print what it would post
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, "token_comments.json")
STATE_FILE = os.path.join(BASE_DIR, "comments_state.json")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
MAX_AGE_H = 72

FALLBACK = {
    "moments": "Which line got you the most? 👇",
    "cars": "What's the first car you're stealing in GTA 6? 👇",
    "police": "Would you run or give up in this chase? 👇",
    "water": "Boat or jet ski in Vice City? 👇",
    "heist": "Loud or quiet - how are you doing your first heist? 👇",
    "city": "What's the first place you're visiting in Vice City? 👇",
}
_BAD = re.compile(r"https?://|www\.|\bleak", re.I)


def question_from(description: str, category: str | None) -> str:
    """Last question sentence of the description's teaser (the part before the uploader's CTA/hashtags)."""
    teaser = (description or "").split("\n\n")[0]
    qs = [s.strip() for s in re.findall(r"[^.!?\n]*\?", teaser) if len(s.strip()) > 12]
    q = qs[-1] if qs else ""
    if not q or _BAD.search(q) or len(q) > 180:
        return FALLBACK.get(category or "", "What would you do first in GTA 6? 👇")
    return q + " 👇"


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(creds.to_json())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    if not os.path.exists(TOKEN_FILE):
        print("ℹ️ first_comment: chybi token_comments.json (spust auth_comments.py) - nic nekomentuji.")
        return 0
    hist = _load(HISTORY_FILE, [])
    hist = hist if isinstance(hist, list) else hist.get("videos", [])
    recent = [h for h in hist if isinstance(h, dict) and h.get("video_id")
              and time.time() - float(h.get("time") or 0) < MAX_AGE_H * 3600]
    state = _load(STATE_FILE, {})
    todo = [h for h in recent if h["video_id"] not in state]
    if not todo:
        return 0
    yt = _service()
    me = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    items = yt.videos().list(part="status,snippet", id=",".join(h["video_id"] for h in todo)).execute().get("items", [])
    info = {i["id"]: i for i in items}
    for h in todo:
        vid = h["video_id"]
        it = info.get(vid)
        if not it or it["status"].get("privacyStatus") != "public":
            continue  # still scheduled (private until publishAt) - next run
        # Idempotent even without the state file: skip when the channel already commented.
        threads = yt.commentThreads().list(part="snippet", videoId=vid, maxResults=50, order="time").execute()
        mine = [t for t in threads.get("items", []) if t["snippet"]["topLevelComment"]["snippet"]
                .get("authorChannelId", {}).get("value") == me]
        if mine:
            state[vid] = mine[0]["id"]
            continue
        text = question_from(it["snippet"].get("description", ""), h.get("category"))
        print(f"💬 {h.get('title')}: {text}")
        if args.dry:
            continue
        try:
            res = yt.commentThreads().insert(part="snippet", body={"snippet": {
                "videoId": vid, "topLevelComment": {"snippet": {"textOriginal": text}}}}).execute()
            state[vid] = res["id"]
        except Exception as e:  # comments disabled / quota: try again next run, never break the bot
            print(f"⚠️ first_comment: {vid} selhalo: {str(e)[:160]}")
    if not args.dry:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1)
        os.replace(tmp, STATE_FILE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
