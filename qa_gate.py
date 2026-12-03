#!/usr/bin/env python3
"""
qa_gate.py - last check before a Short is uploaded. Any failed check -> the slot is skipped (nothing public).

Checks:
  1. script score from the cheap reviewer (video_narrator.review_script) >= 7 and all hard rules passed
  2. CTA outro present at the end and really inside the rendered file
  3. length inside the bounds of the length variant
  4. no clip with burned-in dialogue subtitles that are not cropped away (sub_crop), no untagged / skip clip
  5. the render itself: video + audio stream, duration matches the timeline

Every result is appended to qa_log.jsonl (read by the morning summary and the daily ops agent).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
QA_LOG = BASE_DIR / "qa_log.jsonl"
MIN_SCRIPT_SCORE = 7
LENGTH_BOUNDS = {"short": (20.0, 42.0), "long": (36.0, 62.0), "moments": (25.0, 62.0)}  # seconds, incl. the CTA outro


def _probe(path: str) -> dict[str, Any]:
    try:
        res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                              "-of", "json", path], capture_output=True, text=True, timeout=60)
        data = json.loads(res.stdout or "{}")
        return {"duration": float(data.get("format", {}).get("duration", 0) or 0),
                "streams": [s_.get("codec_type") for s_ in data.get("streams", [])]}
    except Exception:
        return {"duration": 0.0, "streams": []}


def check(narrated: dict[str, Any], out_path: str, broll_dir: str) -> tuple[bool, list[str], dict[str, Any]]:
    """Returns (ok, reasons_failed, metrics)."""
    reasons: list[str] = []
    review = narrated.get("review") or {}
    segments = narrated.get("segments") or []
    variant = narrated.get("length_variant", "short")
    total = float(narrated.get("total_duration") or 0.0)

    # 1. script review
    score = review.get("score")
    if not review.get("scored_by_model"):
        reasons.append("scenar nebyl ohodnocen levnym modelem (reviewer nedostupny)")
    elif score is None or score < MIN_SCRIPT_SCORE:
        reasons.append(f"skore scenare {score}/10 < {MIN_SCRIPT_SCORE}")
    if review.get("problems") and not review.get("ok"):
        reasons.append("scenar: " + "; ".join(str(p) for p in review["problems"][:3])[:300])

    # 2. CTA
    last = segments[-1] if segments else {}
    if not last.get("is_cta"):
        reasons.append("chybi CTA outro na konci")
    elif float(last.get("duration") or 0) < 1.0:
        reasons.append(f"CTA prilis kratke ({float(last.get('duration') or 0):.1f} s)")

    # 3. length
    lo, hi = LENGTH_BOUNDS.get(variant, LENGTH_BOUNDS["short"])
    if not lo <= total <= hi:
        reasons.append(f"delka {total:.1f} s mimo rozsah {variant} {lo:.0f}-{hi:.0f} s")

    # 4. dialogue subtitles / unknown clips
    try:
        from clip_index import load_index
        idx = load_index(broll_dir)
    except Exception:
        idx = {}
    bad_subs, untagged = [], []
    for name in narrated.get("used_clips") or []:
        if str(name).startswith("moment_"):
            continue  # game-dialogue moments: subtitles are cropped at harvest (sub_crop), audio is the point
        info = idx.get(name)
        if not info or "has_subtitles" not in info:
            untagged.append(name)
        elif info.get("category") == "skip" or (info.get("has_subtitles") and not info.get("sub_crop")):
            bad_subs.append(name)  # (subtitles with a measured sub_crop are cropped away by the renderer)
    if bad_subs:
        reasons.append("klipy s titulky dialogu / skip: " + ", ".join(bad_subs[:4]))
    if untagged:
        reasons.append("klipy bez kontroly titulku (neotagovane): " + ", ".join(untagged[:4]))

    # 5. render
    pr = _probe(out_path)
    if "video" not in pr["streams"] or "audio" not in pr["streams"]:
        reasons.append(f"render nema video+audio stopu ({pr['streams']})")
    if total > 0 and abs(pr["duration"] - total) > 1.5:
        reasons.append(f"render {pr['duration']:.1f} s nesedi s casovou osou {total:.1f} s (CTA mohlo byt useknute)")

    metrics = {"score": score, "duration": round(total, 1), "render_duration": round(pr["duration"], 1),
               "variant": variant, "cta": bool(last.get("is_cta"))}
    return (not reasons), reasons, metrics


def log_result(record: dict[str, Any]) -> None:
    rec = {"time": int(time.time()), **record}
    try:
        with QA_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_log(hours: float = 24.0) -> list[dict[str, Any]]:
    cutoff = time.time() - hours * 3600
    out = []
    try:
        for line in QA_LOG.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if float(rec.get("time", 0)) >= cutoff:
                out.append(rec)
    except OSError:
        pass
    return out
