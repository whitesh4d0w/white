#!/usr/bin/env python3
"""
analytics_engine.py - the bot learns from its own results.

Every cycle (1-3 cheap API calls, no Gemini):
  1. Lists the channel's uploads (YouTube Data API) and pulls per-video stats from the YouTube Analytics API:
     views, average % viewed, average view duration, likes, shares, subscribers gained.
  2. Joins them with what the bot knows about each video from history.json (topic, angle, category, hook).
  3. Builds a "learning" summary:
       - best / worst recent videos with their numbers -> shown to the scriptwriter as examples
       - weights per category and per angle -> trend_engine.choose_topic() picks winners more often
     Videos younger than 36 h are ignored (their numbers are not settled yet).

Needs a separate token with read-only analytics access (token_analytics.json). Create it once on your PC:
  python auth_analytics.py      -> copy token_analytics.json to /root/gta6_shorts_bot/ on the LXC
Without that token everything here is skipped silently and the bot works as before.

CLI check:  venv/bin/python3 analytics_engine.py
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
TOKEN_FILE = BASE_DIR / "token_analytics.json"
PERF_FILE = BASE_DIR / "performance.json"
HISTORY_FILE = BASE_DIR / "history.json"
SCOPES = [
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.readonly",
]
MIN_AGE_HOURS = 36
LENGTH_VARIANTS = ("short", "long", "moments")  # moments = game-dialogue format (moments_video.py)
LONG_FROM_SEC = 40.0  # older videos without a stored variant are classified by their duration


def length_variant_of(entry: dict[str, Any]) -> str | None:
    """'short' / 'long' from the stored variant, else from the stored duration, else None (unknown)."""
    v = entry.get("length_variant")
    if v in LENGTH_VARIANTS:
        return v
    try:
        dur = float(entry.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0:
        return None
    return "long" if dur >= LONG_FROM_SEC else "short"
METRICS = "views,engagedViews,averageViewPercentage,averageViewDuration,likes,shares,subscribersGained"


def _norm_title(t: str) -> str:
    t = re.sub(r"#\w+", "", t or "")
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def _services():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    if not TOKEN_FILE.exists():
        return None, None
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    return yt, yta


def _list_uploads(yt, max_items: int = 200) -> list[dict[str, Any]]:
    ch = yt.channels().list(part="contentDetails", mine=True).execute()
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    out, token = [], None
    while len(out) < max_items:
        resp = yt.playlistItems().list(part="snippet,contentDetails", playlistId=uploads,
                                       maxResults=50, pageToken=token).execute()
        for it in resp.get("items", []):
            out.append({
                "video_id": it["contentDetails"]["videoId"],
                "title": it["snippet"].get("title", ""),
                "published": it["contentDetails"].get("videoPublishedAt") or it["snippet"].get("publishedAt"),
            })
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def _query_metrics(yta, video_ids: list[str], start: str, end: str) -> dict[str, dict[str, float]]:
    stats: dict[str, dict[str, float]] = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        resp = yta.reports().query(
            ids="channel==MINE", startDate=start, endDate=end, metrics=METRICS,
            dimensions="video", filters="video==" + ",".join(chunk), maxResults=200,
        ).execute()
        cols = [h["name"] for h in resp.get("columnHeaders", [])]
        for row in resp.get("rows", []) or []:
            rec = dict(zip(cols, row))
            vid = rec.pop("video")
            stats[vid] = {k: float(v) for k, v in rec.items()}
    return stats


def refresh_performance(history: list[dict] | None = None) -> dict[str, dict[str, Any]]:
    """Fetch fresh numbers. Returns {video_id: record}; {} when analytics is not set up or fails."""
    try:
        yt, yta = _services()
    except Exception as e:
        print(f"   [Analytics] prihlaseni selhalo: {str(e)[:120]}")
        return {}
    if yt is None:
        return {}
    try:
        uploads = _list_uploads(yt)
        if not uploads:
            return {}
        start = min(u["published"][:10] for u in uploads if u.get("published"))
        end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        metrics = _query_metrics(yta, [u["video_id"] for u in uploads], start, end)
    except Exception as e:
        print(f"   [Analytics] API chyba: {str(e)[:160]}")
        return {}

    hist = history or []
    by_id = {e.get("video_id"): e for e in hist if isinstance(e, dict) and e.get("video_id")}
    by_title = {_norm_title(e.get("title", "")): e for e in hist if isinstance(e, dict) and e.get("title")}

    perf: dict[str, dict[str, Any]] = {}
    for u in uploads:
        h = by_id.get(u["video_id"]) or by_title.get(_norm_title(u["title"])) or {}
        m = metrics.get(u["video_id"], {})
        perf[u["video_id"]] = {
            "title": u["title"],
            "published": u["published"],
            "views": m.get("views", 0.0),
            "avg_view_pct": m.get("averageViewPercentage", 0.0),
            # engagedViews / views = viewers who did not swipe in the first seconds: the number that decides
            # whether YouTube pushes a Short past its ~1k test batch (Dec 2026: 47-64 % on every video).
            "engaged_pct": round(100.0 * m.get("engagedViews", 0.0) / m["views"], 1) if m.get("views") else None,
            "avg_view_sec": m.get("averageViewDuration", 0.0),
            "likes": m.get("likes", 0.0),
            "shares": m.get("shares", 0.0),
            "subs": m.get("subscribersGained", 0.0),
            "topic": h.get("topic"),
            "angle": h.get("angle"),
            "category": h.get("category"),
            "hook_line": h.get("hook_line"),
            "duration": h.get("duration"),
            "length_variant": length_variant_of(h),
        }
    PERF_FILE.write_text(json.dumps({"fetched_at": int(time.time()), "videos": perf}, indent=1,
                                    ensure_ascii=False), encoding="utf-8")
    print(f"   [Analytics] statistiky {len(perf)} videi aktualizovany.")
    return perf


def _score(r: dict[str, Any]) -> float:
    # Reach (log views) x how well the Short held people. Since 2026-12-21 mostly the engaged share (did not swipe
    # in the first seconds): every video got the same ~1k test batch, so views alone could not tell them apart.
    # "average % viewed" is capped at 100 (tiny looping videos exceed it) and only adds a little.
    avp = min(max(r.get("avg_view_pct", 0.0), 0.0), 100.0) / 100.0
    eng = r.get("engaged_pct")
    hold = 0.6 + 0.4 * avp if eng is None else 0.25 + 0.6 * float(eng) / 100.0 + 0.15 * avp
    return math.log10(r.get("views", 0) + 10) * hold


def _age_hours(r: dict[str, Any]) -> float:
    try:
        pub = datetime.fromisoformat(str(r["published"]).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - pub).total_seconds() / 3600
    except Exception:
        return 1e9


def summarize(perf: dict[str, dict[str, Any]], window_days: int = 30) -> dict[str, Any] | None:
    # Analytics lags ~2-3 days: 0 views on a 2-day-old video is missing data, not a flop.
    settled = [r for r in perf.values() if MIN_AGE_HOURS <= _age_hours(r) <= window_days * 24
               and (r.get("views", 0) > 0 or _age_hours(r) > 96)]
    if len(settled) < 4:
        return None
    for r in settled:
        r["_score"] = _score(r)
    ranked = sorted(settled, key=lambda r: r["_score"], reverse=True)
    mean = sum(r["_score"] for r in settled) / len(settled)

    def weights(field: str) -> dict[str, float]:
        groups: dict[str, list[float]] = {}
        for r in settled:
            if r.get(field):
                groups.setdefault(r[field], []).append(r["_score"])
        out = {}
        for k, vals in groups.items():
            prior_n = 3  # shrink small samples towards the channel mean
            est = (sum(vals) + prior_n * mean) / (len(vals) + prior_n)
            out[k] = round(max(0.5, min(2.0, est / mean)), 3) if mean > 0 else 1.0
        return out

    def line(r: dict[str, Any]) -> str:
        clean_title = re.sub(r"#\w+", "", r["title"]).strip()
        bits = ['"' + clean_title + '"', f'{int(r["views"])} views',
                f'{min(r["avg_view_pct"], 100):.0f}%+ avg viewed' if r["avg_view_pct"] > 100 else f'{r["avg_view_pct"]:.0f}% avg viewed']
        if r.get("engaged_pct") is not None:
            bits.append(f'{r["engaged_pct"]:.0f}% did not swipe away')
        if r.get("hook_line"):
            bits.append(f'hook: "{r["hook_line"]}"')
        if r.get("angle"):
            bits.append(f'angle: {r["angle"]}')
        if r.get("length_variant"):
            dur = f' {float(r["duration"]):.0f}s' if r.get("duration") else ""
            bits.append(f'length: {r["length_variant"]}{dur}')
        return "  - " + " | ".join(bits)

    best, worst = ranked[:4], ranked[-3:]
    text = ("THIS CHANNEL'S REAL RESULTS (last 30 days, updated automatically - copy what works, avoid what flopped):\n"
            "- BEST:\n" + "\n".join(line(r) for r in best) +
            "\n- WORST:\n" + "\n".join(line(r) for r in worst if r not in best))
    return {
        "text": text,
        "category_weights": weights("category"),
        "angle_weights": weights("angle"),
        "length_weights": weights("length_variant"),
        "n_videos": len(settled),
    }


def choose_length_variant(history: list[dict] | None, learning: dict[str, Any] | None = None) -> str:
    """
    Alternate short / long. Once analytics has a clear winner (weight ratio >= 1.25, needs a few settled
    videos of both lengths thanks to the shrinkage in summarize), pick the winner 2x as often,
    but never the same length three times in a row so the loser keeps getting measured.
    """
    import random

    recent = [length_variant_of(e) for e in (history or []) if isinstance(e, dict)]
    recent = [v for v in recent if v in ("short", "long")]  # the moments format is chosen separately
    last = recent[-1] if recent else None
    other = {"short": "long", "long": "short"}
    weights = (learning or {}).get("length_weights") or {}
    ws, wl = float(weights.get("short", 1.0)), float(weights.get("long", 1.0))
    if not ("short" in weights and "long" in weights) or max(ws, wl) / max(min(ws, wl), 1e-6) < 1.25:
        return other[last] if last else "short"
    if len(recent) >= 2 and recent[-1] == recent[-2]:
        return other[recent[-1]]
    winner = "short" if ws > wl else "long"
    return winner if random.random() < 2 / 3 else other[winner]


def load_learning(history: list[dict] | None = None, refresh: bool = True) -> dict[str, Any] | None:
    """Main entry for auto_bot: refresh (if possible) and summarize. Never raises."""
    try:
        perf = refresh_performance(history) if refresh else {}
        if not perf and PERF_FILE.exists():
            perf = json.loads(PERF_FILE.read_text(encoding="utf-8")).get("videos", {})
        return summarize(perf) if perf else None
    except Exception as e:
        print(f"   [Analytics] preskakuji uceni: {str(e)[:140]}")
        return None


if __name__ == "__main__":
    hist = json.loads(HISTORY_FILE.read_text(encoding="utf-8")) if HISTORY_FILE.exists() else []
    learn = load_learning(hist)
    if not learn:
        print("Zadna data (chybi token_analytics.json, API neni povolene, nebo malo videi starsich nez 36 h).")
    else:
        print(learn["text"])
        print("Vahy kategorii:", learn["category_weights"])
        print("Vahy uhlu:", learn["angle_weights"])
        print("Vahy delky:", learn.get("length_weights"))
        print("Dalsi varianta:", choose_length_variant(hist, learn))
