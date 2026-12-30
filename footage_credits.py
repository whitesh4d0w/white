#!/usr/bin/env python3
"""
footage_credits.py - registry of Creative Commons (CC BY) gameplay sources and the credit they require.

CC BY allows commercial reuse and edits, but the author must be named. Clip names contain the YouTube id of their
source, so the credit of a finished video follows from its used_clips (uploader.py description, TikTok caption).

  venv/bin/python3 footage_credits.py --add ID [ID ...]   register sources; refused unless YouTube itself shows the
                                                          Creative Commons licence on that video
  venv/bin/python3 footage_credits.py --list

The licence flag alone is not enough: re-uploaders tick it on other people's videos (Dec 2026: a "CC" walkthrough
with the exact title and length of another channel's upload). Check that the channel records its own gameplay first.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDITS_FILE = os.path.join(BASE_DIR, "footage_credits.json")
MAX_LINES = 6
REUPLOADERS = {"Alitiger"}  # CC flag on copies of other channels' videos


def load() -> dict[str, dict[str, str]]:
    try:
        with open(CREDITS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _sources(used_clips: list | None) -> list[str]:
    reg = load()
    names = [str(c) for c in used_clips or []]
    return [vid for vid in reg if any(vid in n for n in names)]


def description_credit(used_clips: list | None) -> str:
    """Credit block for the YouTube description, '' when no CC BY footage was used."""
    reg, ids = load(), _sources(used_clips)
    if not ids:
        return ""
    by_channel: dict[str, list[str]] = {}
    for vid in ids:
        by_channel.setdefault(reg[vid]["channel"], []).append(vid)
    lines = [f"{ch}: " + ", ".join(f"youtu.be/{v}" for v in vids) for ch, vids in by_channel.items()]
    return ("Gameplay footage (edited), CC BY - creativecommons.org/licenses/by/3.0\n" + "\n".join(lines[:MAX_LINES]))


def caption_credit(used_clips: list | None) -> str:
    """Short credit for the TikTok caption."""
    reg = load()
    channels = list(dict.fromkeys(reg[v]["channel"] for v in _sources(used_clips)))
    return f" | Gameplay: {', '.join(channels)} (CC BY)" if channels else ""


def add(ids: list[str]) -> int:
    reg, bad = load(), 0
    for vid in ids:
        if len(vid) != 11:
            print(f"⛔ {vid}: neplatne ID")
            bad += 1
            continue
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "--skip-download", "--no-warnings", "--print",
                            "%(license)s\t%(channel)s\t%(title)s", f"https://www.youtube.com/watch?v={vid}"],
                           capture_output=True, text=True, timeout=120)
        parts = r.stdout.strip().split("\t")
        if r.returncode != 0 or len(parts) != 3 or "creative commons" not in parts[0].lower():
            print(f"⛔ {vid}: licence CC neni potvrzena ({parts[0][:60] or 'nelze nacist'}) - nepridavam")
            bad += 1
            continue
        if parts[1] in REUPLOADERS:
            print(f"⛔ {vid}: {parts[1]} nahrava cizi videa - nepridavam")
            bad += 1
            continue
        reg[vid] = {"channel": parts[1], "title": parts[2], "license": "CC BY"}
        print(f"✅ {vid}: {parts[1]} | {parts[2][:70]}")
    tmp = CREDITS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(reg, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, CREDITS_FILE)
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--add", nargs="+", metavar="ID")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.add:
        raise SystemExit(add(a.add))
    for k, v in load().items():
        print(k, "|", v["channel"], "|", v["title"][:80])
