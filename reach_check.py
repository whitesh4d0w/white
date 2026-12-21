"""Reach + repetition check for the daily ops agent (read-only, no Gemini).

Prints for the last N published videos: age, live view count (YouTube Data API, read-only analytics token),
how many B-roll clips were already used in earlier videos, music track and title.
Flags: a video older than 24 h with < REACH_MIN views ("DOSAH"), clip reuse >= half ("OPAKOVANI").
Added 2026-12-21: from Dec 19 every new Short got 1-16 views and nobody noticed for 2 days.
"""
import argparse
import collections
import json
import os
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REACH_MIN = 150


def load_history() -> list:
    with open(os.path.join(BASE_DIR, "history.json"), encoding="utf-8") as fh:
        h = json.load(fh)
    return h if isinstance(h, list) else h.get("videos", [])


def live_views(ids: list) -> dict:
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_authorized_user_file(os.path.join(BASE_DIR, "token_analytics.json"))
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    out = {}
    for i in range(0, len(ids), 50):
        for it in yt.videos().list(part="statistics", id=",".join(ids[i:i + 50])).execute().get("items", []):
            out[it["id"]] = int(it.get("statistics", {}).get("viewCount", 0))
    return out


def engaged_share(ids: list) -> dict:
    """video_id -> engagedViews / views in % (Analytics lags ~2 days; baseline Dec 2026: 47-64 %, goal 70+)."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    import datetime
    creds = Credentials.from_authorized_user_file(os.path.join(BASE_DIR, "token_analytics.json"))
    ya = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    end = datetime.date.today().isoformat()
    start = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
    r = ya.reports().query(ids="channel==MINE", startDate=start, endDate=end, metrics="views,engagedViews",
                           dimensions="video", filters="video==" + ",".join(ids)).execute()
    return {row[0]: 100.0 * row[2] / row[1] for row in r.get("rows", []) if row[1]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=int, default=10)
    args = ap.parse_args()
    hist = [v for v in load_history() if isinstance(v, dict)]
    seen = collections.Counter()
    rows = []
    for v in hist:
        clips = [c for c in v.get("used_clips") or [] if not str(c).startswith("moment_")]
        reused = sum(1 for c in clips if seen[c])
        seen.update(clips)
        rows.append((v, reused, len(clips)))
    rows = rows[-args.last:]
    try:
        views = live_views([v.get("video_id") for v, _, _ in rows if v.get("video_id")])
    except Exception as e:  # token problems must not hide the rest
        print(f"⚠️ views nelze nacist: {type(e).__name__}")
        views = {}
    try:
        eng = engaged_share([v.get("video_id") for v, _, _ in rows if v.get("video_id")])
    except Exception as e:
        print(f"⚠️ engaged views nelze nacist: {type(e).__name__}")
        eng = {}
    low = 0
    for v, reused, n in rows:
        age_h = (time.time() - float(v.get("time") or 0)) / 3600
        vc = views.get(v.get("video_id"))
        flags = []
        if vc is not None and age_h >= 24 and vc < REACH_MIN:
            flags.append("DOSAH")
            low += 1
        if n and reused * 2 >= n:
            flags.append("OPAKOVANI")
        e = eng.get(v.get("video_id"))
        e_txt = f"{e:3.0f} %" if e is not None else "  ? "
        print(f"{age_h:5.0f} h | {str(vc):>5} views | nepreskocilo {e_txt} | klipy {reused}/{n} uz pouzite | "
              f"{v.get('length_variant', '?'):7} | {v.get('music') or '-':20} | {v.get('title')}"
              + (f"  <-- {', '.join(flags)}" if flags else ""))
    print("(nepreskocilo = engagedViews/views z Analytics, ~2 dny zpozdeni; zaklad 55-60 %, cil 70 %+)")
    if low >= 2:
        print(f"❗ {low} videi starsich 24 h ma pod {REACH_MIN} zhlednuti: YouTube je skoro neukazuje.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
