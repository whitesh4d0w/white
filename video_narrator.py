"""
video_narrator.py - Video-First (Watch-Then-Narrate) engine for GTA 6 Shorts.

Workflow:
1. Select a cohesive/varied sequence of B-roll clips from `broll_dir` (avoiding
   recent repeats via `history`) and render a silent raw montage (`montage_raw.mp4`).
2. Have Gemini Vision actually watch the assembled montage via `client.files.upload`
   (waiting for ACTIVE state and always deleting the remote file in `finally`),
   with inline video bytes and timestamped frame-strip fallbacks plus active
   Gemini 3.x model failover.
3. Produce a 1:1 clip-segmented GTA 6 Shorts commentary script tied directly to
   what appears on screen in each clip's timestamp window.
4. Synthesize TTS per segment (Gemini TTS with Edge-TTS fallback), normalize each
   segment to frame-aligned 44.1 kHz WAV, concatenate the voiceover track, and
   render `synced_video_path` with each clip locked frame-accurately to its
   spoken segment duration.
"""

from __future__ import annotations

import array
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import time
import uuid
import wave
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

try:
    from config import (
        BASE_DIR as CONFIG_BASE_DIR,
        FFMPEG_PATH as CONFIG_FFMPEG_PATH,
        FPS as CONFIG_FPS,
        TARGET_HEIGHT as CONFIG_TARGET_HEIGHT,
        TARGET_WIDTH as CONFIG_TARGET_WIDTH,
    )
except ImportError:
    import imageio_ffmpeg

    CONFIG_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    CONFIG_FFMPEG_PATH = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
    CONFIG_TARGET_WIDTH = 1080
    CONFIG_TARGET_HEIGHT = 1920
    CONFIG_FPS = 30

try:
    from clip_index import load_index as _load_clip_index, relevance as _clip_relevance
    from clip_index import fill_quality as _fill_quality, is_low_quality as _is_low_quality
    from clip_index import quality_score as _quality_score
except ImportError:  # clip index is optional
    _load_clip_index = lambda broll_dir: {}
    _fill_quality = lambda broll_dir, names=None: 0
    _is_low_quality = lambda info: False
    _quality_score = lambda info: 0.5
    _clip_relevance = lambda clip, keywords: 0


FFMPEG_BIN = CONFIG_FFMPEG_PATH
TARGET_WIDTH = CONFIG_TARGET_WIDTH
TARGET_HEIGHT = CONFIG_TARGET_HEIGHT
FPS = CONFIG_FPS

SAMPLE_RATE = 44100
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS  # 1470 samples per 30fps video frame

MIN_CLIP_BYTES = 50_000
MAX_INLINE_VIDEO_BYTES = 18 * 1024 * 1024
VISION_MAX_CALLS = 4  # per script draft, across models and fallback paths
VALID_CATEGORIES = ("cars", "police", "water", "heist", "city")
VALID_MODES = ("auto", "news", "breakdown")

# Model roles (decided 2026-12):
#   SCRIPT_MODELS  = the Vision scriptwriter, the one step where quality pays off -> Carbon first.
#   UTILITY_MODELS = everything else (trends, clip tagging, legacy text) -> Hydrogen first.
#   gemini-4-carbon   = strongest Gemini 4 (paid tier only)
#   gemini-4-argon    = fast frontier Gemini 4 (paid tier only)
#   gemini-4-hydrogen = everyday Gemini 4 (has a free tier)
# gemini-3.7-flash / gemini-3.5-flash are deprecated aliases (auto-routed to 3.8 / 3.6), so they are not listed.
SCRIPT_MODELS = [
    # Budget 300 CZK/month (Dec 2026): Hydrogen (free tier + $1.50/$7.50) and 3.8 Flash write the scripts;
    # Carbon / Argon ($4/$20, no free tier) are only the very last fallback.
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-4-carbon",
    "gemini-4-argon",
]
UTILITY_MODELS = [  # trends, facts, script review (QA), titles, legacy text
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
]
VISION_MODELS = SCRIPT_MODELS  # backwards-compatible name

# Short length variants. auto_bot alternates them (analytics_engine.choose_length_variant) and stores the
# variant in history.json, so the analytics can learn which length works better.
#   beats       = how many clips/beats the scriptwriter must pick (one clip per beat)
#   words       = words per beat
#   speech_sec  = target spoken runtime WITHOUT the fixed ~2.5 s CTA outro
#   candidates  = clips shown to Vision, preview = seconds per candidate in the silent montage
LENGTH_VARIANTS: dict[str, dict[str, Any]] = {
    "short": {"beats": (8, 9), "words": "6-8", "speech_sec": "25-27", "candidates": 20, "preview": 2.0,
              "total_label": "~30 s", "max_words": 64},
    # Gemini TTS speaks ~2.2 words/s: 12 beats x 8 words ~ 44 s + CTA ~ 47-50 s (8-11 words gave 61 s).
    "long": {"beats": (11, 13), "words": "7-9", "speech_sec": "42-46", "candidates": 26, "preview": 1.6,
             "total_label": "~50 s", "max_words": 100},
}

# The CTA is never left to the scriptwriter (it got dropped or cut off). A fixed outro is appended to every
# Short; its Gemini TTS audio is generated once per line and cached in assets/cta/ (costs nothing afterwards).
CTA_LINES = [
    "Like and subscribe for daily GTA 6 tips!",
    "Subscribe for a new GTA 6 secret every day!",
    "Hit like and subscribe for more GTA 6!",
    "Like and subscribe so you don't miss the next one!",
    "Subscribe for more GTA 6 tricks like this!",
    "Drop a like and subscribe for daily GTA 6!",
]
CTA_CACHE_DIR = os.path.join(CONFIG_BASE_DIR, "assets", "cta")

# Spoken outro off (2026-12-21): Analytics retention showed a median of only 48 % of the viewers who reached the
# ~3 s "like and subscribe" outro stayed to the end (the two best Shorts, made before the outro, kept ~98 %),
# and it brought 24 subs in 47k views. Shorts reward completion and loops, so the video now ends on the payoff;
# the CTA is the LIKE & SUBSCRIBE badge over the last 3.2 s (whisper_engine). True = old outro back.
SPOKEN_CTA_OUTRO = False
CTA_BADGE_LINE = "badge: LIKE & SUBSCRIBE | DAILY GTA 6"


def is_billing_exhausted(err_text: str) -> bool:
    """402 / prepaid credits gone: account-wide, no model or retry can succeed -> stop immediately."""
    e = (err_text or "").lower()
    if "prepayment" in e or "credits are depleted" in e or "rozpocet vycerpan" in e:
        return True  # (the last one = our own monthly budget guard in gemini_client)
    # A bare "402" can also be part of a timestamped file name, so require an API-style context.
    return bool(re.search(r"\b402\b", e)) and any(k in e for k in ("resource_exhausted", "payment", "credit", "billing"))


def is_model_unavailable_for_key(err_text: str) -> bool:
    """
    True when a model can never work with this API key (wrong tier, no billing, unknown model),
    so failover should skip it immediately instead of burning retries and sleeps.
    """
    e = err_text.lower()
    return (
        "404" in e or "not_found" in e
        or ("invalid_argument" in e and "model" in e)
        or "403" in e or "permission_denied" in e
        or "billing" in e or "free_tier" in e or "free tier" in e
        or "limit: 0" in e or "limit 0" in e
    )


def rank_models(discovered: list[str], priority: list[str]) -> list[str]:
    """Order models: our priority list first (only those the key can see), unknown newer gemini-4 models last
    (they may be expensive: the budget decides, not novelty)."""
    if not discovered:
        return list(priority)
    ordered = [m for m in priority if m in discovered]
    ordered += [d for d in discovered if d.lower().startswith("gemini-4") and d not in ordered]
    return ordered or list(priority)

TTS_MODELS = [
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-3.8-flash",
]

EDGE_FALLBACK_VOICE = "en-US-AndrewNeural"
EDGE_FALLBACK_RATE = "+3%"


class VideoNarratorError(RuntimeError):
    """Raised when Video-First assembly or Vision narration fails."""


class LowClipVarietyError(VideoNarratorError):
    """The chosen beats use too few different clips (repetitive picture) -> retry as a NEWS multicut."""


class BillingExhaustedError(VideoNarratorError):
    """Gemini returned 402 (prepaid credits depleted). The cycle must skip the slot, not fall back."""


def _load_api_key(api_key: str | None = None, broll_dir: str | None = None) -> str:
    """Resolve GEMINI_API_KEY from argument, environment, or .env files."""
    if api_key and api_key.strip():
        return api_key.strip()

    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    candidate_envs = [Path(CONFIG_BASE_DIR) / ".env"]
    if broll_dir:
        broll_path = Path(broll_dir).resolve()
        candidate_envs.extend([
            broll_path.parent / ".env",
            broll_path.parent.parent / ".env",
        ])

    for env_path in candidate_envs:
        if not env_path.is_file():
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#") or "=" not in stripped:
                        continue
                    k, v = stripped.split("=", 1)
                    if k.strip() == "GEMINI_API_KEY":
                        val = v.strip().strip('"').strip("'")
                        if val:
                            os.environ.setdefault("GEMINI_API_KEY", val)
                            return val
        except OSError:
            continue

    raise VideoNarratorError("GEMINI_API_KEY not found in argument, environment, or .env.")


def _classify_clip(filename: str) -> str:
    """Classify a B-roll clip filename into a semantic GTA 6 category."""
    base = os.path.basename(filename).lower()
    for cat in VALID_CATEGORIES:
        if base.startswith(f"{cat}_"):
            return cat
    if any(k in base for k in ("police", "cop", "pursuit", "chase", "spike", "sirens", "spotlight", "armored")):
        return "police"
    if any(k in base for k in ("robbery", "vault", "heist", "weapons", "shootout", "loot", "gun", "gas_station")):
        return "heist"
    if any(k in base for k in ("water", "boat", "airboat", "hovercraft", "swamp", "everglades", "beach", "storm", "yacht", "ocean")):
        return "water"
    if any(k in base for k in ("car", "drift", "drive", "cruise", "customization", "speeding", "convertible", "motorcycle", "buggy")):
        return "cars"
    return "city"


def _find_ffprobe() -> str | None:
    """Locate ffprobe if installed on the system."""
    probe = shutil.which("ffprobe")
    if probe:
        return probe
    if FFMPEG_BIN:
        sibling = Path(FFMPEG_BIN).with_name("ffprobe" + Path(FFMPEG_BIN).suffix)
        if sibling.is_file():
            return str(sibling)
    return None


def probe_media_duration(file_path: str) -> float:
    """Return media duration in seconds using wave, ffprobe, or ffmpeg -i fallback."""
    if file_path.lower().endswith(".wav") and os.path.isfile(file_path):
        try:
            with wave.open(file_path, "rb") as w:
                rate = w.getframerate()
                if rate > 0:
                    return w.getnframes() / float(rate)
        except Exception:
            pass

    ffprobe = _find_ffprobe()
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    file_path,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            dur = float(res.stdout.strip())
            if dur > 0:
                return dur
        except Exception:
            pass

    try:
        res = subprocess.run(
            [FFMPEG_BIN, "-nostdin", "-i", file_path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return hrs * 3600.0 + mins * 60.0 + secs
    except Exception:
        pass

    return 0.0


def _extract_recent_history(history: list[dict] | None) -> tuple[dict[str, int], list[str], list[str]]:
    """
    Extract clip recency/usage counts, recent titles, and recent categories from history.
    Returns (clip_last_age_or_score, recent_titles, recent_categories) where
    clip_recency maps clip basename -> recency rank (higher = used more recently).
    """
    clip_recency: dict[str, int] = {}
    recent_titles: list[str] = []
    recent_categories: list[str] = []

    if not history:
        return clip_recency, recent_titles, recent_categories

    for entry in history[-15:]:
        if not isinstance(entry, dict):
            continue
        title = entry.get("title")
        if isinstance(title, str) and title.strip():
            recent_titles.append(title.strip())
        cat = entry.get("category")
        if isinstance(cat, str) and cat.strip().lower() in VALID_CATEGORIES:
            recent_categories.append(cat.strip().lower())

    # Scan full history (newest has highest recency score) so all 150+ clips rotate before repeating
    for age_idx, entry in enumerate(history, start=1):
        if not isinstance(entry, dict):
            continue
        clip_name = entry.get("clip_name")
        if isinstance(clip_name, str) and clip_name.strip():
            clip_recency[os.path.basename(clip_name.strip())] = age_idx
        used = entry.get("used_clips")
        if isinstance(used, list):
            for name in used:
                if isinstance(name, str) and name.strip():
                    clip_recency[os.path.basename(name.strip())] = age_idx

    return clip_recency, recent_titles, recent_categories


def discover_broll_clips(broll_dir: str, probe_all: bool = False) -> list[dict[str, Any]]:
    """Discover valid MP4 B-roll clips in `broll_dir` with classification and durations."""
    if not broll_dir or not os.path.isdir(broll_dir):
        raise VideoNarratorError(f"B-roll directory does not exist: {broll_dir}")

    clips: list[dict[str, Any]] = []
    clip_index = _load_clip_index(broll_dir) or {}
    for entry in sorted(Path(broll_dir).glob("*.mp4")):
        if not entry.is_file():
            continue
        try:
            if entry.stat().st_size <= MIN_CLIP_BYTES:
                continue
        except OSError:
            continue

        dur = probe_media_duration(str(entry)) if probe_all else 4.5
        if dur < 0.8:
            continue

        info = clip_index.get(entry.name) or {}
        if info.get("category") == "skip":
            continue  # cutscene / menu / black frame according to the index
        if info.get("has_subtitles") and not info.get("sub_crop"):
            continue  # dialogue subtitles that cannot be cropped away
        idx_cat = info.get("category")
        clips.append({
            "clip_path": str(entry),
            "clip_name": entry.name,
            "category": idx_cat if idx_cat in VALID_CATEGORIES else _classify_clip(entry.name),
            "src_dur": dur,
            "desc": info.get("desc", ""),
            "keywords": info.get("keywords", []) or [],
            "luma": info.get("luma"),
            "sharp": info.get("sharp"),
            "sub_crop": info.get("sub_crop") if info.get("has_subtitles") else None,
        })

    if not clips:
        raise VideoNarratorError(f"No valid B-roll MP4 clips (> {MIN_CLIP_BYTES} bytes) found in {broll_dir}")

    return clips


def sub_crop_filter(frac: Any) -> str:
    """ffmpeg prefix that cuts `frac` of the height off the bottom (burned-in game subtitles) and keeps 9:16:
    the same fraction is taken from the sides, anchored at the top centre; the later scale zooms back up."""
    try:
        f = float(frac or 0.0)
    except (TypeError, ValueError):
        return ""
    if f <= 0.0 or f > 0.3:
        return ""
    k = 1.0 - f
    return f"crop=trunc(iw*{k:.4f}/2)*2:trunc(ih*{k:.4f}/2)*2:trunc(iw*{f / 2:.4f}):0,"


RECENT_CLIP_VIDEOS = 12  # a B-roll clip may return only after this many videos


def _preview_seconds(n_candidates: int) -> float:
    """Seconds per candidate in the silent Vision montage (keeps the montage ~40 s for any candidate count)."""
    if n_candidates > 22:
        return 1.6
    if n_candidates > 14:
        return 2.0
    return 3.0


def _order_by_freshness(
    pool: list[dict[str, Any]],
    clip_recency: dict[str, int],
    keywords: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Order clips: clips seen in the last RECENT_CLIP_VIDEOS videos go last (Dec 2026: police topics reused
    10 of 11 clips -> near-duplicate videos, reach dropped to ~0); then most relevant, then never-seen/oldest."""
    shuffled = list(pool)
    random.shuffle(shuffled)
    newest = max(clip_recency.values(), default=0)
    cutoff = newest - RECENT_CLIP_VIDEOS

    def key(c: dict[str, Any]) -> tuple:
        rec = clip_recency.get(c["clip_name"], 0)
        return (rec > cutoff and rec > 0, -_clip_relevance(c, keywords), rec)

    return sorted(shuffled, key=key)


def select_clip_sequence(
    clips: list[dict[str, Any]],
    mode: str = "auto",
    category: str | None = None,
    target_clips: int = 10,
    history: list[dict] | None = None,
    candidate_clips: int | None = None,
    keywords: list[str] | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """
    Select a cohesive sequence of clips for raw montage assembly.
    Returns (effective_mode, selected_category, clip_plan).
    """
    if mode not in VALID_MODES:
        raise VideoNarratorError(f"Unsupported mode '{mode}'. Expected one of {VALID_MODES}.")

    target_count = max(1, int(target_clips))
    count = max(target_count, int(candidate_clips)) if candidate_clips is not None else target_count
    clip_recency, _, recent_categories = _extract_recent_history(history)

    # Group clips by semantic category
    by_cat: dict[str, list[dict[str, Any]]] = {c: [] for c in VALID_CATEGORIES}
    for clip in clips:
        cat = clip["category"]
        if cat in by_cat:
            by_cat[cat].append(clip)

    # Choose category: prefer ONE cohesive category with >= target_count (or >= 8) clips
    req_cat = category.strip().lower() if isinstance(category, str) and category.strip() else None
    if req_cat and req_cat in VALID_CATEGORIES and by_cat[req_cat]:
        selected_category = req_cat
    else:
        non_empty = [c for c in VALID_CATEGORIES if by_cat[c]]
        if not non_empty:
            selected_category = "city"
        else:
            min_cohesive = max(8, target_count) if any(len(by_cat[c]) >= max(8, target_count) for c in non_empty) else 8
            cohesive_cats = [c for c in non_empty if len(by_cat[c]) >= min_cohesive]
            if not cohesive_cats:
                cohesive_cats = [c for c in non_empty if len(by_cat[c]) >= target_count]

            if cohesive_cats:
                # Prefer specific thematic categories (cars/heist/police/water) over broad catch-all 'city'
                # when they have enough fresh clips, for tighter visual cohesion.
                specific_cats = [c for c in cohesive_cats if c != "city"]
                preferred_cats = specific_cats or cohesive_cats
                fresh_pool_cats = [
                    c for c in preferred_cats
                    if sum(1 for x in by_cat[c] if clip_recency.get(x["clip_name"], 0) == 0) >= min(target_count, len(by_cat[c]))
                ]
                pool_cats = fresh_pool_cats or preferred_cats
                non_recent = [c for c in pool_cats if c not in recent_categories[-2:]]
                selected_category = random.choice(non_recent or pool_cats)
            else:
                # Fallback: pick the richest category (avoiding recent if tied)
                max_len = max(len(by_cat[c]) for c in non_empty)
                richest = [c for c in non_empty if len(by_cat[c]) == max_len]
                non_recent = [c for c in richest if c not in recent_categories[-2:]]
                selected_category = random.choice(non_recent or richest)

    # Resolve auto mode
    if mode == "auto":
        effective_mode = random.choice(["news", "breakdown"])
    else:
        effective_mode = mode

    cat_pool = by_cat.get(selected_category) or clips
    ordered_cat = _order_by_freshness(cat_pool, clip_recency, keywords)
    ordered_all = _order_by_freshness(clips, clip_recency, keywords)

    # Keep the Short visually unified in `selected_category`:
    # 1) Unseen clips in the chosen category
    # 2) Previously used clips in the chosen category (oldest first)
    # 3) Only if the chosen category has fewer than `count` clips on disk, top up from other categories
    seen_names: set[str] = set()
    unique_pool: list[dict[str, Any]] = []
    for c in ordered_cat:
        if c["clip_name"] not in seen_names:
            seen_names.add(c["clip_name"])
            unique_pool.append(c)
    if keywords:
        # Strong topic matches from other categories are worth more than weak same-category filler.
        strong = [c for c in ordered_all if c["clip_name"] not in seen_names and _clip_relevance(c, keywords) >= 2]
        weak_tail = [c for c in unique_pool if _clip_relevance(c, keywords) == 0]
        head = [c for c in unique_pool if _clip_relevance(c, keywords) > 0]
        for c in strong:
            seen_names.add(c["clip_name"])
        unique_pool = sorted(head + strong, key=lambda c: -_clip_relevance(c, keywords)) + weak_tail
    if len(unique_pool) < count:
        for c in ordered_all:
            if c["clip_name"] not in seen_names:
                seen_names.add(c["clip_name"])
                unique_pool.append(c)

    plan: list[dict[str, Any]] = []

    if effective_mode == "breakdown":
        hero_candidates = [c for c in ordered_cat if c["src_dur"] >= 2.2] or ordered_cat
        hero = hero_candidates[0]
        selected_category = hero["category"] if hero["category"] in VALID_CATEGORIES else selected_category

        # Segment 0: Hero clip establishing shot
        plan.append({**hero, "start_trim": 0.0, "effect": "normal"})

        # Segment 1: Hero clip detail zoom / slow-mo replay
        if count >= 2:
            detail_trim = min(0.6, max(0.0, hero["src_dur"] - 2.2))
            plan.append({**hero, "start_trim": round(detail_trim, 2), "effect": "breakdown_slowmo"})

        # Remaining supporting clips: same-category fresh clips first
        supp_source = [c for c in unique_pool if c["clip_name"] != hero["clip_name"]] or ordered_cat

        # The offset must be fixed before the loop: `idx - len(plan)` was always 0 because plan grows
        # every iteration, so every supporting candidate used to be the same clip.
        n_hero = len(plan)
        for idx in range(n_hero, count):
            chosen = supp_source[(idx - n_hero) % len(supp_source)]
            occ = sum(1 for p in plan if p["clip_name"] == chosen["clip_name"])
            if occ == 0:
                trim_start = 0.0
            else:
                max_trim = max(0.0, chosen["src_dur"] - 2.2)
                trim_start = round((occ * 1.4) % max_trim, 2) if max_trim > 0.2 else 0.0
            plan.append({
                **chosen,
                "start_trim": trim_start,
                "effect": "zoom" if idx % 2 == 1 else "normal",
            })
    else:
        # "news" multicut: distinct clips from the cohesive category (start_trim=0.0 for unique clips)
        pool = unique_pool
        used_in_plan: set[str] = set()

        for idx in range(count):
            unused = [c for c in pool if c["clip_name"] not in used_in_plan]
            if unused:
                chosen = unused[0]
            else:
                non_adjacent = [c for c in pool if not plan or c["clip_name"] != plan[-1]["clip_name"]]
                chosen = (non_adjacent or pool)[idx % len(non_adjacent or pool)]

            used_in_plan.add(chosen["clip_name"])
            occ = sum(1 for p in plan if p["clip_name"] == chosen["clip_name"])
            if occ == 0:
                trim_start = 0.0
            else:
                max_trim = max(0.0, chosen["src_dur"] - 2.2)
                trim_start = round((occ * 1.5) % max_trim, 2) if max_trim > 0.2 else 0.0
            plan.append({
                **chosen,
                "start_trim": trim_start,
                "effect": "zoom" if idx % 2 == 1 else "normal",
            })

    # Assign raw montage preview durations (2.0s when >14 candidates, else 3.0s)
    cursor = 0.0
    per_clip_preview = _preview_seconds(len(plan))
    for idx, item in enumerate(plan):
        avail = max(1.0, item["src_dur"] - item["start_trim"])
        preview_dur = round(min(per_clip_preview, avail), 3)
        item["index"] = idx
        item["preview_dur"] = preview_dur
        item["raw_start"] = round(cursor, 3)
        cursor += preview_dur
        item["raw_end"] = round(cursor, 3)

    return effective_mode, selected_category, plan


def render_raw_montage(plan: list[dict[str, Any]], montage_raw_path: str) -> str:
    """Assemble the silent raw B-roll montage video (`montage_raw.mp4`) before Vision watching."""
    os.makedirs(os.path.dirname(os.path.abspath(montage_raw_path)), exist_ok=True)

    inputs: list[str] = []
    filters: list[str] = []
    concat_labels: list[str] = []

    for idx, item in enumerate(plan):
        start_trim = item["start_trim"]
        preview_dur = item["preview_dur"]
        if start_trim > 0.05:
            inputs.extend(["-ss", f"{start_trim:.3f}", "-i", item["clip_path"]])
        else:
            inputs.extend(["-i", item["clip_path"]])
        filters.append(
            f"[{idx}:v]trim=duration={preview_dur:.3f},"
            f"setpts=PTS-STARTPTS,fps={FPS},"
            f"{sub_crop_filter(item.get('sub_crop'))}"
            # 360p is plenty for Vision at media_resolution LOW (cheaper upload, fewer tokens)
            f"scale=360:640:force_original_aspect_ratio=increase,"
            f"crop=360:640,setsar=1,format=yuv420p[v{idx}]"
        )
        concat_labels.append(f"[v{idx}]")

    filters.append(f"{''.join(concat_labels)}concat=n={len(plan)}:v=1:a=0[vout]")

    cmd = [
        FFMPEG_BIN, "-y", "-nostdin",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        montage_raw_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0 or not os.path.isfile(montage_raw_path) or os.path.getsize(montage_raw_path) < 10_000:
        raise VideoNarratorError(f"FFmpeg raw montage assembly failed: {(res.stderr or '')[-500:]}")

    return montage_raw_path


def _extract_frame_strip(montage_raw_path: str, plan: list[dict[str, Any]], temp_dir: str, run_id: str) -> list[tuple[int, str, float]]:
    """Extract 2 timestamped JPEG frames per segment window as a Vision fallback."""
    frames: list[tuple[int, str, float]] = []
    for item in plan:
        idx = item["index"]
        seg_len = max(0.4, item["raw_end"] - item["raw_start"])
        for f_idx, frac in enumerate((0.25, 0.75)):
            ts = round(item["raw_start"] + seg_len * frac, 3)
            out_jpg = os.path.join(temp_dir, f"{run_id}_frame_{idx:02d}_{f_idx}.jpg")
            cmd = [
                FFMPEG_BIN, "-y", "-nostdin",
                "-ss", f"{ts:.3f}",
                "-i", montage_raw_path,
                "-vframes", "1", "-q:v", "3",
                out_jpg,
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 1000:
                frames.append((idx, out_jpg, ts))
    return frames


def _angle_text(angles: dict[str, str], angle: str | None, length_variant: str) -> str:
    """Angle instructions (top3 stays a top 3 in both lengths: 2-3 beats per point fill the long variant)."""
    return angles.get(angle, angle or "")


def _build_vision_prompt(
    plan: list[dict[str, Any]],
    mode: str,
    category: str,
    recent_titles: list[str],
    target_clips: int = 10,
    topic: dict[str, Any] | None = None,
    learning_text: str | None = None,
    length_variant: str = "short",
    blocked_title_patterns: dict[str, str] | None = None,
    revision_note: str = "",
) -> str:
    """Build the Viral Shorts Director Watch-Then-Narrate prompt."""
    spec = LENGTH_VARIANTS.get(length_variant, LENGTH_VARIANTS["short"])
    windows_desc = "\n".join(
        f"- Candidate Clip {item['index']}: {item['raw_start']:.2f}s to {item['raw_end']:.2f}s"
        + (f"  (auto-tag hint: {item['desc']})" if item.get("desc") else "")
        + ("  [LOW QUALITY: dark/blurry - never the final beat]" if _is_low_quality(item) else "")
        for item in plan
    )
    past_str = ", ".join(f'"{t}"' for t in recent_titles[-12:]) if recent_titles else "None"
    try:
        from trend_engine import load_tuning as _load_tuning
        _notes = _load_tuning().get("script_notes", [])
    except Exception:
        _notes = []
    notes_block = ("\nEDITOR NOTES (from the channel's daily review):\n" + "\n".join(f"- {n}" for n in _notes) + "\n"
                   if _notes else "")
    revision_block = notes_block
    if revision_note:
        revision_block += ("\nYOUR PREVIOUS DRAFT WAS REJECTED BY THE EDITOR. Fix exactly these problems this time:\n"
                          + revision_note.strip() + "\n")
    blocked_line = ""
    if blocked_title_patterns:
        labels = [_PATTERN_LABELS.get(k, '"' + v + '"') for k, v in blocked_title_patterns.items()]
        blocked_line = ("\n- BANNED right now (pattern used by one of the last 4 videos): " + "; ".join(labels) +
                        ". Pick a different pattern.")
    n_candidates = len(plan)
    min_sel = min(spec["beats"][0], n_candidates)
    max_sel = min(target_clips, n_candidates)

    mode_guidance = (
        "SCENE BREAKDOWN ARC: Open with the strongest visual hook, then zoom into the core mechanic/detail, and escalate through supporting evidence clips."
        if mode == "breakdown"
        else "FAST-PACED VIRAL STORY ARC: Weave the clips into ONE unified GTA 6 topic with a clear Hook -> Escalation -> Climax/Payoff."
    )

    results_block = learning_text or (
        "THIS CHANNEL'S REAL RESULTS (learn from them):\n"
        "- BEST: \"GTA 6's New Weapon Wheel Changes Everything!\" (77% stayed to watch, hook about losing GTA 5's infinite\n"
        "  pocket rockets), \"Do This Before Your First GTA 6 Heist\", \"GTA 6's New Heist Mechanics Change Everything!\".\n"
        "  -> concrete change vs GTA 5, practical advice, one broad gameplay pillar.\n"
        "- WORST (0 views): micro-details (\"Ankle Monitor\", \"Ray-Tracing\", \"Beach NPC Density\"), fear-bait\n"
        "  (\"Will Terrify You!\", \"Pure Nightmare Fuel\") and the same topic twice in one day."
    )
    if topic:
        try:
            from trend_engine import ANGLES as _ANGLES
        except Exception:
            _ANGLES = {}
        facts = topic.get("facts") or []
        facts_txt = "\n".join(f"  - {f}" for f in facts) if facts else "  (none - describe only what the clips show)"
        topic_block = (
            f"TOPIC FOR THIS SHORT ({'trending now' if topic.get('source') == 'trend' else 'evergreen'}): {topic.get('topic')}\n"
            f"ANGLE: {_angle_text(_ANGLES, topic.get('angle'), length_variant)}\n"
            f"VERIFIED FACTS you may state (from today's web search; state nothing else as fact):\n{facts_txt}\n"
            + (f"STRONGEST HOOK FACT: {topic.get('hook_fact')}\n" if topic.get("hook_fact") else "")
            + ("Every tip / difference / mistake you state MUST be one of the VERIFIED FACTS above (reworded is fine);\n"
               "never invent extra ones. Show each fact on the clip that illustrates it best.\n"
               if topic.get("angle") in ("top3", "stop_doing", "gta5_vs_6") and facts else "")
            + (_countdown_plan(length_variant) + "\n" if topic.get("angle") == "top3" else "")
            + "Build the whole Short around this topic. Pick the candidate clips that SHOW it best; reject the rest.\n"
            "If the clips cannot support the topic at all, stay as close to it as the footage allows - never describe\n"
            "things that are not on screen."
        )
    else:
        topic_block = f"COHESIVE THEME: {category.upper()} - find ONE compelling topic in these clips."

    return f"""You are an elite viral GTA 6 YouTube Shorts Director & Scriptwriter watching {n_candidates} candidate gameplay clips ({plan[-1]['raw_end']:.2f}s total).

CONTEXT: Grand Theft Auto VI is OUT NOW (released November 19, 2026). Viewers are PLAYING the game.
Never call anything a "leak", never say "when GTA 6 drops", never claim patents, insiders or unconfirmed facts.
Only state things that are clearly visible in the clips or are well-known confirmed features. If unsure, describe what is on screen.

CANDIDATE CLIP WINDOWS (WATCH EVERY CLIP):
{windows_desc}

MODE: {mode.upper()}
{mode_guidance}

{topic_block}

{results_block}

TITLE RULES:
- One BROAD core gameplay pillar: heists, weapons, driving/car physics, police/wanted system, the open world, money, wildlife/Everglades.
- Vary the wording. Allowed patterns: "GTA 6's [System] Changes Everything!", "[Vice City / GTA 6]'s [Feature] Is Next Level!",
  "GTA 6 [System] Are Insane!", "Nobody Noticed This GTA 6 [System] Detail", "Do This Before Your First GTA 6 [Activity]",
  "GTA 6 Killed This GTA 5 [Feature]", "Stop Doing This In GTA 6 [Activity]", "3 GTA 6 [Topic] Tips You Need".
- Must NOT repeat or closely resemble any recent title: [{past_str}].{blocked_line}
- <= 55 characters. No hashtags in the title.

CRITICAL DIRECTOR & SCRIPTWRITER RULES:
1. STRICT COHESION: reject any candidate clip that does not visually belong to the same setting/theme as your story.
2. ONE UNIFIED STORY (Hook -> Escalation -> Payoff). Never "First we see X... next we see Y...".
3. CLIP SELECTION & REORDERING: pick and reorder ONLY {min_sel}-{max_sel} tightly related clips from 0..{n_candidates - 1} in "selected_indices".
   The FIRST clip must be the most visually striking, action-in-progress shot (movement, explosion, chase, crash) - never a slow establishing shot.
4. STRICT PACING: each "narration" is {spec['words']} words (one clip, no looping).
   HUMAN VOICE: all beats together are ONE script a real creator says out loud to a friend. Write the whole
   script as flowing speech first, then cut it across the clips: a sentence may continue over two beats, use
   contractions (it's, you'll, don't) and connective words (so, but, and here's the thing, which means).
   Never telegraphic fragments like "Cops remember car." Read it aloud in your head - it must sound natural.
   Target spoken runtime: {spec['speech_sec']} seconds ({min_sel}-{max_sel} beats), at most {spec['max_words']} words in total. EVERY beat must add a NEW piece of
   information - no filler, no repeating the hook in other words. Viewers leave gradually when the middle has nothing new.
5. BEAT 0 (the hook, spoken in the first 2 seconds) must be specific and concrete. Use ONE hook type:
   - GTA 5 vs 6 (best on this channel): "In GTA 5 you carried 20 guns. Not anymore..."
   - Warning: "Stop doing this in GTA 6 police chases..."
   - Number/result first: "This heist paid out triple because of one choice..."
   - Contrarian: "GTA 6 quietly killed the old weapon wheel..."
   - Visual directive: "Watch the tires on this car very closely..."
6. MIDDLE BEATS escalate the same topic. VISIBLE-FIRST: every narration must be about something a viewer can
   SEE in that beat's clip (the auto-tag hint says what an independent editor sees there). A fact may only be
   spoken over a clip that shows it; if no clip shows a fact, leave the fact out - fewer facts on the right clips
   beat more facts on the wrong ones. Never narrate button presses, menus, phone apps or HUD details unless that
   clip shows them.
7. FINAL BEAT: the payoff - the most satisfying fact or tip of the Short, as one complete sentence (same word limit).
   Its clip must be bright and sharp: never a clip marked LOW QUALITY.
   Do NOT write any call to action and never mention like/subscribe/comment. The Short ends right after your
   last beat and loops back to beat 0, so end on the payoff - no wrap-up, no "so yeah", no outro.
8. "hook_text": 2-4 ALL-CAPS words shown huge on screen during the first 2 seconds, over the FIRST clip. It must
   add curiosity AND be visibly true in that first clip at second 0 (a "CARS HYDROPLANE NOW" hook over a dry sunny
   street makes viewers swipe: ~45 % leave in the first seconds on this channel). Not a repeat of the title
   (e.g. "COPS PIT YOU NOW" over a PIT manoeuvre, "WATCH HIS TIRES" over a drifting car).
9. "description": 1-2 teaser sentences + a discussion question (no hashtags, do not repeat the script).
10. "category" must be one of: "cars", "police", "water", "heist", "city".
11. No stage directions, timestamps, brackets, markdown, emojis or hashtags in narration.
{revision_block}
Return ONLY valid JSON:
{{
  "title": "Catchy title <= 55 chars",
  "hook_text": "2-4 WORDS",
  "description": "1-2 sentence teaser + comment question",
  "category": "{category}",
  "selected_indices": [0, 1, 2],
  "segments": [
    {{"index": 0, "visual_summary": "...", "narration": "..."}},
    ...
  ]
}}"""


def _clean_narration_text(text: str) -> str:
    """Strip stage directions, timestamps, hashtags, and normalize whitespace."""
    cleaned = re.sub(r"\[[^\]]*\]", "", text or "")
    cleaned = re.sub(r"\*[^*]*\*", "", cleaned)
    cleaned = re.sub(r"#\w+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _clamp_title(title: str, max_len: int = 55) -> str:
    """Ensure title is non-empty and at most `max_len` characters."""
    clean = re.sub(r"\s+", " ", (title or "").strip()).strip('"\'')
    if not clean:
        return "Insane GTA 6 Details You Missed"
    if len(clean) <= max_len:
        return clean
    truncated = clean[:max_len].rsplit(" ", 1)[0].strip()
    return truncated if len(truncated) >= 15 else clean[:max_len].strip()


# Title "skeletons": the same pattern twice in a short window ("... Is Next Level!" on Dec 1 and 2,
# "Nobody Noticed This..." in 4 of 7 dry runs) reads as spam.
TITLE_PATTERN_WINDOW_H = 48
TITLE_PATTERNS: list[tuple[str, str, str]] = [
    # (id, regex on the normalized lower-case title, label shown to the scriptwriter)
    ("changes_everything", r"\bchanges? everything\b", "... Changes Everything!"),
    ("next_level", r"\bnext level\b", "... Is Next Level!"),
    ("insane", r"\b(?:is|are) insane\b", "... Is/Are Insane!"),
    ("unreal", r"\b(?:is|are) unreal\b", "... Is/Are Unreal!"),
    # synonyms count as the same pattern ("Everyone Missed This ... Detail", "Details You Missed")
    ("nobody_noticed", r"\b(?:nobody|no one|everyone|everybody|you|players?|most people)\s+(?:never\s+)?"
                       r"(?:noticed|missed|spotted|saw|knew)\b|\bhidden\b.*\bdetails?\b|\bdetails?$", "Nobody Noticed / Everyone Missed This ..."),
    ("do_this_before", r"^do this before\b", "Do This Before Your First ..."),
    ("killed_this", r"\bkilled this\b", "GTA 6 Killed This GTA 5 ..."),
    ("stop_doing", r"^stop doing\b", "Stop Doing This In ..."),
    ("n_tips", r"^\d+\s.*\btips?\b", "N GTA 6 ... Tips You Need"),
]
_PATTERN_LABELS = {pid: label for pid, _, label in TITLE_PATTERNS}
# Words that must never reach a public title or description (GTA 6 is out; "leak" invites takedowns and distrust).
_BANNED_PUBLIC_RX = re.compile(r"\bleak(?:s|ed|ing)?\b", re.I)
_CTA_RX = re.compile(r"\b(?:subscribe|like (?:and|&) sub|smash (?:that|the) like|hit (?:the )?like)", re.I)


def _norm_title_text(title: str) -> str:
    t = re.sub(r"#\w+", "", title or "").lower().replace("\u2019", "'")
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", t).split())


def title_pattern(title: str) -> str:
    """Pattern id of a title; titles matching no known pattern fall back to their last two words."""
    t = _norm_title_text(title)
    for pid, rx, _ in TITLE_PATTERNS:
        if re.search(rx, t):
            return pid
    words = t.split()
    return ("tail:" + " ".join(words[-2:])) if len(words) >= 2 else ""


TITLE_PATTERN_LAST_N = 4  # the pattern of any of the last 4 videos is banned (plus anything from the last 48 h)
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")


def _output_render_titles(output_dir: str = OUTPUT_DIR) -> list[tuple[float, str]]:
    """(time, title) of rendered Shorts in output/ (dry runs too: they never reach history.json)."""
    out: list[tuple[float, str]] = []
    try:
        for entry in os.scandir(output_dir):
            m = re.match(r"^Short_(.+)_(\d{9,11})\.mp4$", entry.name)
            if m and entry.is_file(follow_symlinks=False):
                out.append((float(m.group(2)), m.group(1).replace("_", " ")))
    except OSError:
        pass
    return out


def recent_title_patterns(history: list[dict] | None, hours: float = TITLE_PATTERN_WINDOW_H,
                          last_n: int = TITLE_PATTERN_LAST_N, include_output: bool = True) -> dict[str, str]:
    """{pattern_id: title} of the last `last_n` videos and of everything from the last `hours`.
    Videos = history.json uploads + renders in output/ (deduplicated by pattern, newest wins)."""
    items: list[tuple[float, str]] = []
    for e in (history or []):
        if isinstance(e, dict) and e.get("title"):
            try:
                items.append((float(e.get("time") or 0), str(e["title"])))
            except (TypeError, ValueError):
                items.append((0.0, str(e["title"])))
    if include_output:
        items.extend(_output_render_titles())
    items.sort(key=lambda x: x[0])
    # A published video is both in history and in output/ (same title, seconds apart): count it once.
    dedup: list[tuple[float, str]] = []
    for t, title in items:
        key = _norm_title_text(title).replace("'", "")
        if dedup and _norm_title_text(dedup[-1][1]).replace("'", "") == key and abs(t - dedup[-1][0]) < 3600:
            continue
        dedup.append((t, title))
    now = time.time()
    out: dict[str, str] = {}
    for pos, (t, title) in enumerate(dedup):
        if (now - t) / 3600.0 <= hours or pos >= len(dedup) - last_n:
            pid = title_pattern(title)
            if pid:
                out[pid] = title
    return out


def clean_public_text(text: str) -> str:
    """Description teaser: drop sentences with a CTA (the uploader adds one) and any 'leak' wording."""
    parts = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text or "").strip())
    return " ".join(p_ for p_ in parts if p_ and not _CTA_RX.search(p_) and not _BANNED_PUBLIC_RX.search(p_)).strip()


def _title_subject(title: str) -> str:
    """'Vice City's Vehicle Lineup Is Next Level!' -> "Vice City's Vehicle Lineup" (best effort)."""
    t = re.sub(r"[!?.]+$", "", (title or "").strip())
    for rx in (r"\s+(?:is|are)\s+(?:next level|insane|unreal)$", r"\s+changes?\s+everything$",
               r"^nobody noticed this\s+", r"^do this before your first\s+", r"^stop doing this in\s+",
               r"\s+detail$"):
        t = re.sub(rx, "", t, flags=re.I)
    return t.strip() or "GTA 6"


def _retitle_fallback(title: str, blocked: set[str]) -> str:
    """Deterministic rewrite into a pattern that is not blocked (used when the cheap model rewrite fails)."""
    subj = _title_subject(title)
    plural = subj.lower().endswith("s") and not subj.lower().endswith("'s")
    verb = "Are" if plural else "Is"
    for cand in (f"{subj} Changes Everything!", f"{subj} {verb} Insane!", f"Nobody Noticed This {subj} Detail",
                 f"{subj} {verb} Next Level!", f"{subj} {verb} Unreal!"):
        if title_pattern(cand) not in blocked and len(cand) <= 55:
            return cand
    return title


def ensure_fresh_title(client: genai.Client | None, title: str, history: list[dict] | None,
                       topic_hint: str = "") -> str:
    """
    Title check: no 'leak' wording and no title pattern already used in the last 48 h.
    A repeat is rewritten by a cheap UTILITY model (one short call), else deterministically.
    """
    clean = _BANNED_PUBLIC_RX.sub("Secret", title or "").strip()
    used = recent_title_patterns(history)
    blocked = set(used)
    pid = title_pattern(clean)
    if pid not in blocked:
        return clean
    print(f"   [Titulek] vzor '{pid}' uz byl v poslednich {TITLE_PATTERN_LAST_N} videich / {TITLE_PATTERN_WINDOW_H} h ('{used[pid]}') - prepisuji.", flush=True)
    if client is not None:
        blocked_txt = ", ".join(_PATTERN_LABELS.get(b, '"' + used[b] + '"') for b in sorted(blocked))
        prompt = (
            "Rewrite this YouTube Shorts title about GTA 6 gameplay. Keep the same subject and meaning.\n"
            f"Title: {clean}\n" + (f"Video is about: {topic_hint}\n" if topic_hint else "") +
            f"Do NOT use these title patterns (used by the last 4 videos): {blocked_txt}.\n"
            "Other allowed patterns: \"Nobody Noticed This GTA 6 [System] Detail\", \"GTA 6 Killed This GTA 5 [Feature]\",\n"
            "\"Stop Doing This In GTA 6 [Activity]\", \"3 GTA 6 [Topic] Tips You Need\", \"GTA 6's [System] Changes Everything!\".\n"
            "<= 55 characters, no hashtags, no emojis, never the word leak. Answer with the title only."
        )
        for model_name in UTILITY_MODELS[:2]:
            try:
                res = client.models.generate_content(model=model_name, contents=prompt)
                cand = _clamp_title((getattr(res, "text", "") or "").strip().splitlines()[0] if getattr(res, "text", "") else "")
                if cand and title_pattern(cand) not in blocked and not _BANNED_PUBLIC_RX.search(cand) and "#" not in cand:
                    print(f"   [Titulek] novy: '{cand}' ({model_name})", flush=True)
                    return cand
            except Exception as exc:
                if is_billing_exhausted(str(exc)):
                    break
                print(f"   [Titulek] {model_name} selhal: {str(exc)[:100]}", flush=True)
    new = _retitle_fallback(clean, blocked)
    print(f"   [Titulek] novy (bez modelu): '{new}'", flush=True)
    return new


def _validate_selected_indices(
    raw_selected: Any,
    candidate_count: int,
    fallback_count: int,
    min_selected: int = 6,
    max_selected: int = 10,
) -> list[int]:
    """Validate optional `selected_indices` from Vision JSON with safe sequential fallback."""
    default_indices = list(range(min(fallback_count, candidate_count)))
    if not isinstance(raw_selected, list) or not raw_selected:
        return default_indices

    parsed: list[int] = []
    seen: set[int] = set()
    for val in raw_selected:
        if isinstance(val, bool) or not isinstance(val, int):
            return default_indices
        if val < 0 or val >= candidate_count or val in seen:
            return default_indices
        seen.add(val)
        parsed.append(val)

    eff_min = min(min_selected, candidate_count)
    eff_max = min(max_selected, candidate_count)
    if not (eff_min <= len(parsed) <= eff_max):
        return default_indices

    return parsed


def _parse_and_validate_vision_json(
    raw_text: str,
    expected_count: int,
    fallback_category: str,
    candidate_count: int | None = None,
    min_selected: int = 6,
    max_selected: int = 10,
) -> dict[str, Any]:
    """Parse Gemini Vision JSON output, validate optional `selected_indices`, and verify segment parity."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Vision response JSON is not an object.")

    total_candidates = candidate_count if candidate_count is not None else expected_count
    selected_indices = _validate_selected_indices(
        data.get("selected_indices"),
        candidate_count=total_candidates,
        fallback_count=expected_count,
        min_selected=min_selected,
        max_selected=max_selected,
    )
    target_seg_count = len(selected_indices)

    raw_segments = data.get("segments")
    if not isinstance(raw_segments, list):
        raise ValueError(f"Expected segments list, got {type(raw_segments).__name__}.")

    def _extract_seg(seg_obj: Any, pos: int) -> dict[str, str]:
        if not isinstance(seg_obj, dict):
            raise ValueError(f"Segment at position {pos} is not an object.")
        visual_summary = re.sub(r"\s+", " ", str(seg_obj.get("visual_summary", "")).strip())
        narration = _clean_narration_text(str(seg_obj.get("narration", "")))
        if not visual_summary or not narration:
            raise ValueError(f"Segment {pos} missing visual_summary or narration.")
        return {"visual_summary": visual_summary, "narration": narration}

    if len(raw_segments) == target_seg_count:
        by_index: dict[int, dict[str, str]] = {}
        for pos, seg in enumerate(raw_segments):
            idx = seg.get("index", pos) if isinstance(seg, dict) else pos
            try:
                idx_int = int(idx)
            except (TypeError, ValueError):
                idx_int = pos
            by_index[idx_int] = _extract_seg(seg, pos)

        if set(by_index.keys()) == set(range(target_seg_count)):
            ordered_segments = [{"index": i, **by_index[i]} for i in range(target_seg_count)]
        else:
            ordered_segments = [{"index": i, **_extract_seg(raw_segments[i], i)} for i in range(target_seg_count)]
    elif len(raw_segments) == total_candidates:
        # Gemini narrated all candidate clips: slice/reorder according to `selected_indices`
        cand_map: dict[int, dict[str, str]] = {}
        for pos, seg in enumerate(raw_segments):
            idx = seg.get("index", pos) if isinstance(seg, dict) else pos
            try:
                idx_int = int(idx)
            except (TypeError, ValueError):
                idx_int = pos
            cand_map[idx_int] = _extract_seg(seg, pos)

        if set(selected_indices).issubset(cand_map.keys()):
            ordered_segments = [{"index": i, **cand_map[cand_idx]} for i, cand_idx in enumerate(selected_indices)]
        else:
            ordered_segments = [{"index": i, **_extract_seg(raw_segments[cand_idx], cand_idx)} for i, cand_idx in enumerate(selected_indices)]
    else:
        raise ValueError(f"Expected {target_seg_count} segments (or {total_candidates}), got {len(raw_segments)}.")

    cat = str(data.get("category", fallback_category)).strip().lower()
    if cat not in VALID_CATEGORIES:
        cat = fallback_category if fallback_category in VALID_CATEGORIES else "city"

    title = _clamp_title(str(data.get("title", "")), max_len=55)
    hook_text = re.sub(r"[^A-Za-z0-9 ?!'$%&-]", "", str(data.get("hook_text", "")).strip()).upper()
    hook_text = " ".join(hook_text.split()[:4])
    description = re.sub(r"\s+", " ", str(data.get("description", "")).strip())
    if not description:
        description = "Look closely at every GTA 6 detail in this clip! What caught your eye first?"

    return {
        "title": title,
        "hook_text": hook_text,
        "description": description,
        "category": cat,
        "selected_indices": selected_indices,
        "segments": ordered_segments,
    }


def _discover_vision_models(client: genai.Client) -> list[str]:
    """Discover active Vision-capable models on the API key, prioritizing Hydrogen & Flash 3.x."""
    discovered: list[str] = []
    try:
        for m in client.models.list():
            m_id = (getattr(m, "name", "") or "").replace("models/", "")
            low = m_id.lower()
            if not m_id:
                continue
            if any(skip in low for skip in ("tts", "embed", "imagen", "image", "audio", "veo")):
                continue
            if low.startswith("gemini-4") or "flash" in low:
                discovered.append(m_id)
    except Exception:
        return list(VISION_MODELS)

    return rank_models(discovered, VISION_MODELS)


def _call_vision_with_failover(
    client: genai.Client,
    contents_builder,
    expected_count: int,
    fallback_category: str,
    models: list[str] | None = None,
    candidate_count: int | None = None,
    min_selected: int = 8,
    max_selected: int = 10,
    call_budget: dict[str, int] | None = None,
) -> tuple[dict[str, Any], str]:
    """
    Gemini Vision with model failover. Cost guards (budget 300 CZK/month): at most 2 attempts per model,
    at most VISION_MAX_CALLS calls per script (shared by all fallback paths via `call_budget`), and an invalid
    JSON answer is retried only once in total - a second invalid JSON stops (VideoNarratorError).
    """
    candidate_models = models or _discover_vision_models(client)
    last_error: Exception | None = None
    budget = call_budget if call_budget is not None else {"calls": 0, "json_errors": 0}

    for model_name in candidate_models:
        is_gemini4 = model_name.lower().startswith("gemini-4")
        # Gemini 4 models think before answering a ~60s video; 35s was too short and forced fallbacks.
        timeout_ms = 120000 if is_gemini4 else 60000
        for attempt in range(1, 3):
            if budget["calls"] >= VISION_MAX_CALLS:
                raise VideoNarratorError(f"limit {VISION_MAX_CALLS} Vision volani na scenar vycerpan: {last_error}")
            try:
                print(f"      -> Vision analýza přes {model_name} (pokus {attempt}/2, "
                      f"zaplacenych odpovedi {budget['calls']}/{VISION_MAX_CALLS})...", flush=True)
                t_cfg = (
                    types.ThinkingConfig(thinking_level="LOW")
                    if is_gemini4
                    else types.ThinkingConfig(thinking_budget=0)
                )
                config = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.7,
                    thinking_config=t_cfg,
                    media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                    http_options=types.HttpOptions(timeout=timeout_ms),
                )
                try:
                    res = client.models.generate_content(
                        model=model_name,
                        contents=contents_builder(),
                        config=config,
                    )
                except Exception as inner_exc:
                    inner_msg = str(inner_exc).lower()
                    if "thinking" in inner_msg or "unsupported" in inner_msg:
                        fallback_cfg = types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.7,
                            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                            http_options=types.HttpOptions(timeout=timeout_ms),
                        )
                        res = client.models.generate_content(
                            model=model_name,
                            contents=contents_builder(),
                            config=fallback_cfg,
                        )
                    else:
                        raise

                budget["calls"] += 1  # only answered (= billed) calls count; 503/429 are not billed
                parsed = _parse_and_validate_vision_json(
                    getattr(res, "text", "") or "",
                    expected_count=expected_count,
                    fallback_category=fallback_category,
                    candidate_count=candidate_count,
                    min_selected=min_selected,
                    max_selected=max_selected,
                )
                return parsed, model_name

            except Exception as exc:
                last_error = exc
                print(f"      ⚠️ {model_name} selhal: {str(exc)[:140]}", flush=True)
                err = str(exc).lower()
                if isinstance(exc, ValueError):  # invalid / incomplete JSON (json.JSONDecodeError is a ValueError)
                    budget["json_errors"] += 1
                    if budget["json_errors"] > 1:
                        raise VideoNarratorError(f"Vision vratil chybny JSON i po 1 opakovani: {str(exc)[:200]}")
                    continue
                if is_billing_exhausted(err):
                    raise BillingExhaustedError(f"Gemini kredit vycerpan (402) na {model_name}: {str(exc)[:200]}")
                if is_model_unavailable_for_key(err):
                    print(f"      -> {model_name} neni pro tento API klic dostupny, zkousim dalsi model.", flush=True)
                    break
                if "429" in err or "resource_exhausted" in err or "quota" in err:
                    time.sleep(min(4.0 * attempt, 8.0))
                elif "503" in err or "unavailable" in err or "high demand" in err:
                    time.sleep(4.0)
                elif "504" in err or "deadline" in err or "timeout" in err or "timed out" in err:
                    time.sleep(1.5)
                else:
                    # JSON validation error or transient failure: brief pause and retry
                    time.sleep(1.0)

    raise VideoNarratorError(f"Vision generation failed across models {candidate_models}: {last_error}")


# ----------------------------------------------------------------------------- script review (before TTS/render)
SCRIPT_REVIEW_MIN_SCORE = 7
SCRIPT_REVIEW_RETRIES = 2  # at most 2 targeted text-only repairs after the Vision draft (+1 visual-only last resort)

REVIEW_PROMPT = """You are a strict YouTube Shorts editor. Rate this GTA 6 Short script BEFORE it is recorded.

TOPIC: {topic}
ANGLE: {angle}
VERIFIED FACTS: {facts}
TITLE: {title}
ON-SCREEN HOOK TEXT: {hook_text}

FULL SCRIPT AS SPOKEN: {full_script}

BEATS (each beat is spoken over one gameplay clip; "clip shows" comes from an independent auto-tagger,
"writer saw" from the scriptwriter):
{beats}

Score 1-10 (10 = ready to publish; 9-10 only if a real viewer would not notice it was written by AI). Judge mainly:
1. ONE TOPIC: every beat serves the same single topic (no unrelated detours, no generic filler).
2. HOOK DELIVERS: the hook text and beat 0 must be visibly true in beat 0's clip (what "clip shows" says) -
   a hook the first clip does not show = score 6 at most (viewers swipe in the first 2 s). The title, hook text
   and first beat promise something, and the beats really deliver it
   (e.g. "3 tips" -> three real, concrete tips; "GTA 5 vs 6" -> real differences). The TITLE must describe
   the WHOLE video: a countdown of three different details needs a title about all three, not about one of them
   (title about one point of a list = score 6 at most).
3. BEAT FITS CLIP: each narration fits its clip's subject and kind of action (a driving tip over a driving clip
   fits; a beat about boats, menus or phone apps over a car clip does not). The clip does not have to prove every
   detail of a verified fact. A beat that names a mechanic the clip clearly cannot show is a mismatch.
4. SOUNDS HUMAN (read FULL SCRIPT above aloud): natural spoken flow like a real creator, the hook sets up what
   follows (a countdown is announced before "Number 3"), points connect, no choppy robotic fragments, no point
   that is just a part or a conclusion of another point. Choppy or robotic = score 6 at most.
Also penalise vague claims, invented facts beyond the verified ones, and beats that repeat each other.
Leaving a verified fact out or keeping it short is FINE - never ask for more facts or more detail.

Return ONLY JSON: {{"score": 7, "one_topic": true, "hook_delivers": true, "mismatched_beats": [3],
"problems": ["short concrete fix instruction", "..."]}}"""

_COUNTDOWN_WORDS = {3: ("number 3", "number three"), 2: ("number 2", "number two"), 1: ("number 1", "number one")}


def repeated_beats(chosen: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """(beat, earlier beat) pairs that show the same footage. Allowed: the breakdown slow-mo replay of the
    previous beat's clip (intentional detail shot)."""
    first: dict[str, int] = {}
    out = []
    for i, c in enumerate(chosen):
        name = c.get("clip_name")
        if name in first:
            j = first[name]
            if not (c.get("effect") == "breakdown_slowmo" and i == j + 1):
                out.append((i, j))
        else:
            first[name] = i
    return out


def _low_thinking(model_name: str) -> Any:
    # thinking_budget=0 is rejected (400) by gemini-3.5-flash-lite; thinking_level LOW works on 3.5+ and gemini-4
    return types.ThinkingConfig(thinking_level="LOW")


def countdown_problems(narrations: list[str]) -> list[str]:
    """top3 rule: 'Number 3', 'Number 2', 'Number 1' all spoken, in order, 1-2 hook beats first,
    2-3 beats per point (the final point runs to the end)."""
    marks: dict[int, int] = {}
    for i, n in enumerate(narrations):
        t = re.sub(r"[^a-z0-9 ]", " ", (n or "").lower())
        t = " ".join(t.split())
        for num, words in _COUNTDOWN_WORDS.items():
            if num not in marks and any(re.search(r"\b" + w + r"\b", t) for w in words):
                marks[num] = i
    missing = [k for k in (3, 2, 1) if k not in marks]
    if missing:
        return ["Countdown incomplete: the beats must literally say " +
                ", ".join(f"'Number {k}'" for k in missing) + " (Number 3, Number 2 and Number 1 all spoken)."]
    p3, p2, p1, n = marks[3], marks[2], marks[1], len(narrations)
    if not p3 < p2 < p1:
        return ["Countdown order must be Number 3 -> Number 2 -> Number 1."]
    probs = []
    if not 1 <= p3 <= 2:
        probs.append(f"Use 1-2 hook beats before 'Number 3' (now {p3}).")
    for name, length in (("3", p2 - p3), ("2", p1 - p2), ("1", n - p1)):
        if not 2 <= length <= 3:
            probs.append(f"Point Number {name} has {length} beat(s); every point needs 2-3 beats about that one point.")
    return probs


def _countdown_plan(length_variant: str) -> str:
    spec = LENGTH_VARIANTS.get(length_variant, LENGTH_VARIANTS["short"])
    lo, hi = spec["beats"]
    return (f"COUNTDOWN BEAT PLAN ({lo}-{hi} beats): 1-2 hook beats that SAY what is being counted down, in words a "
            f"person would use (e.g. \"Three things Vice City cops do that GTA 5 cops never did.\"), then Number 3, "
            f"Number 2, Number 1 with 2-3 beats each (say 'Number 3' / 'Number 2' / 'Number 1' at the start of the "
            f"first beat of each point). The three points are three DIFFERENT facts - never one fact split into "
            f"parts, and never a conclusion or a how-to as a point. Number 1 is the most surprising one.")


def review_script(
    client: genai.Client | None,
    vision_data: dict[str, Any],
    plan: list[dict[str, Any]],
    topic: dict[str, Any] | None,
    category: str,
    length_variant: str = "short",
) -> dict[str, Any]:
    """Hard rules + one cheap UTILITY-model score. Returns {"ok", "score", "problems": [..]}."""
    sel = vision_data.get("selected_indices") or []
    segs = vision_data.get("segments") or []
    chosen = [plan[i] for i in sel if 0 <= i < len(plan)]
    narrations = [str(sg.get("narration", "")) for sg in segs]
    hard: list[str] = []
    angle = (topic or {}).get("angle") if isinstance(topic, dict) else None
    if angle == "top3":
        hard += countdown_problems(narrations)
    max_words = LENGTH_VARIANTS.get(length_variant, LENGTH_VARIANTS["short"])["max_words"]
    n_words = sum(len(n.split()) for n in narrations)
    if n_words > max_words:
        hard.append(f"The script has {n_words} words; the {length_variant} Short allows at most {max_words}. "
                    "Shorten beats or drop the weakest one.")
    if chosen and _is_low_quality(chosen[-1]):
        hard.append(f"The final beat uses clip {sel[-1]}, which is dark or blurry. End on a bright, sharp clip "
                    "(any clip not marked LOW QUALITY).")
    for i_, j_ in repeated_beats(chosen):
        hard.append(f"Beat {i_} shows the same footage as beat {j_} (viewers notice repeats). Move beat {i_} to "
                    "a different candidate clip that is not marked (used) or (same footage as ...).")
    if chosen:
        n_unique = len({c["clip_name"] for c in chosen})
        if n_unique < max(4, (len(chosen) + 1) // 2):
            hard.append(f"Only {n_unique} different clips for {len(chosen)} beats - use more different clips.")

    score, llm_probs = None, []
    if client is not None and segs:
        beats = "\n".join(
            f"{i}. clip shows: {(chosen[i].get('desc') if i < len(chosen) else '') or '?'} | writer saw: "
            f"{sg.get('visual_summary', '')} | narration: \"{sg.get('narration', '')}\""
            for i, sg in enumerate(segs))
        facts = (topic or {}).get("facts") if isinstance(topic, dict) else None
        prompt = REVIEW_PROMPT.format(
            topic=((topic or {}).get("topic") if isinstance(topic, dict) else None) or f"(free topic, {category} clips)",
            angle=angle or "-", facts="; ".join(facts) if facts else "(none)",
            title=vision_data.get("title", ""), hook_text=vision_data.get("hook_text", ""), beats=beats,
            full_script=" ".join(narrations))
        for model_name in UTILITY_MODELS[:2]:
            try:
                res = client.models.generate_content(
                    model=model_name, contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1,
                                                   thinking_config=_low_thinking(model_name),
                                                   http_options=types.HttpOptions(timeout=90000)))
                data = json.loads((getattr(res, "text", "") or "").strip())
                score = max(1, min(10, int(round(float(data.get("score"))))))
                llm_probs = [str(x).strip() for x in (data.get("problems") or []) if str(x).strip()][:5]
                mism = [int(x) for x in (data.get("mismatched_beats") or []) if str(x).lstrip("-").isdigit()]
                if mism:
                    llm_probs.append("Narration does not match the clip in beat(s) " + ", ".join(map(str, mism[:6])) +
                                     ": describe what those clips show or pick other clips.")
                print(f"   [Kontrola] skore {score}/10 ({model_name})", flush=True)
                break
            except Exception as exc:
                if is_billing_exhausted(str(exc)):
                    raise BillingExhaustedError(f"Gemini kredit vycerpan (402) pri kontrole scenare: {str(exc)[:160]}")
                print(f"   [Kontrola] {model_name} selhal: {str(exc)[:120]}", flush=True)
    if score is None:
        print("   [Kontrola] hodnoceni modelem nedostupne - plati jen pevna pravidla.", flush=True)
    for h in hard:
        print(f"   [Kontrola] pravidlo: {h}", flush=True)
    ok = not hard and (score is None or score >= SCRIPT_REVIEW_MIN_SCORE)
    return {"ok": ok, "score": score if score is not None else SCRIPT_REVIEW_MIN_SCORE,
            "scored_by_model": score is not None,
            "problems": hard + (llm_probs if (score or 10) < SCRIPT_REVIEW_MIN_SCORE else []), "hard": hard}


REPAIR_MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash"]

REPAIR_PROMPT = """You are fixing a GTA 6 YouTube Short script that an editor rejected. Do NOT write a new script:
keep every beat that has no problem word for word, and fix only what the editor lists.

TOPIC: {topic}
VERIFIED FACTS (state nothing else as fact): {facts}
TITLE: {title}
HOOK TEXT: {hook_text}

CURRENT BEATS (beat. [clip index] what the clip shows | narration):
{beats}

EDITOR'S PROBLEMS:
{problems}

ALL CANDIDATE CLIPS (index: what it shows){extra}:
{candidates}

HOW TO FIX:
- A beat that does not match its clip: either rewrite the narration so it talks about what that clip shows, or
  move the beat to an unused candidate clip whose description fits the narration. Prefer the option that keeps
  the topic. Each clip index at most once.
- If a fact has no fitting clip, drop the fact (rewrite that beat about what is visible, still on topic).
- Each narration {words} words, at most {max_words} words in total, {lo}-{hi} beats. The last beat is the payoff
  and must not use a clip marked LOW QUALITY. No call to action, no like/subscribe.{countdown}
- Keep it sounding like ONE natural spoken script (contractions, connective words, a sentence may run over two
  beats); fix choppy fragments the editor mentions.
- Change the title or hook text only if the editor says they do not deliver.
- "visual_summary" = what that beat's clip shows (copy the candidate description).

Return ONLY JSON: {{"title": "...", "hook_text": "...", "description": "...", "category": "{category}",
"selected_indices": [...], "segments": [{{"index": 0, "visual_summary": "...", "narration": "..."}}, ...]}}"""


def repair_script(
    client: Any,
    draft: dict[str, Any],
    review: dict[str, Any],
    plan: list[dict[str, Any]],
    topic: dict[str, Any] | None,
    category: str,
    length_variant: str = "short",
    target_clips: int = 10,
) -> dict[str, Any] | None:
    """Targeted, text-only fix of a rejected draft (cheap: no video). Returns a validated draft or None."""
    if client is None:
        return None
    spec = LENGTH_VARIANTS.get(length_variant, LENGTH_VARIANTS["short"])
    sel = draft.get("selected_indices") or []
    segs = draft.get("segments") or []
    beats = "\n".join(
        f"{i}. [clip {sel[i] if i < len(sel) else '?'}] "
        f"{(plan[sel[i]].get('desc') if i < len(sel) and 0 <= sel[i] < len(plan) else '') or sg.get('visual_summary', '')}"
        f" | \"{sg.get('narration', '')}\""
        for i, sg in enumerate(segs))
    used_names = {plan[i]["clip_name"] for i in sel if 0 <= i < len(plan)}
    first_idx: dict[str, int] = {}
    for it in plan:
        first_idx.setdefault(it["clip_name"], it["index"])
    candidates = "\n".join(
        f"{it['index']}: {it.get('desc') or '(no description)'}"
        + ("  [LOW QUALITY]" if _is_low_quality(it) else "")
        + (f"  (same footage as {first_idx[it['clip_name']]})" if first_idx[it["clip_name"]] != it["index"] else "")
        + ("  (used)" if it["clip_name"] in used_names else "")
        for it in plan)
    angle = (topic or {}).get("angle") if isinstance(topic, dict) else None
    facts = (topic or {}).get("facts") if isinstance(topic, dict) else None
    prompt = REPAIR_PROMPT.format(
        topic=((topic or {}).get("topic") if isinstance(topic, dict) else None) or f"(free topic, {category} clips)",
        facts="; ".join(facts) if facts else "(none - describe only what the clips show)",
        title=draft.get("title", ""), hook_text=draft.get("hook_text", ""), beats=beats,
        problems="\n".join(f"- {p_}" for p_ in review.get("problems") or []) or "- Make every beat match its clip.",
        extra="", candidates=candidates, words=spec["words"], max_words=spec["max_words"],
        lo=spec["beats"][0], hi=min(target_clips, len(plan)), category=category,
        countdown=("\n- Keep the countdown: " + _countdown_plan(length_variant)) if angle == "top3" else "")
    for model_name in REPAIR_MODELS:
        try:
            res = client.models.generate_content(
                model=model_name, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.4,
                                                   thinking_config=_low_thinking(model_name),
                                                   http_options=types.HttpOptions(timeout=90000)))
            fixed = _parse_and_validate_vision_json(
                getattr(res, "text", "") or "", expected_count=len(sel) or min(target_clips, len(plan)),
                fallback_category=category, candidate_count=len(plan),
                min_selected=min(spec["beats"][0], len(plan)), max_selected=min(target_clips, len(plan)))
            print(f"   [Oprava] cilena oprava scenare pres {model_name}.", flush=True)
            return fixed
        except Exception as exc:
            if is_billing_exhausted(str(exc)):
                raise BillingExhaustedError(f"Gemini kredit vycerpan (402) pri oprave scenare: {str(exc)[:160]}")
            print(f"   [Oprava] {model_name} selhal: {str(exc)[:120]}", flush=True)
    return None


def _upload_and_wait_active(client: genai.Client, video_path: str, timeout_sec: float = 60.0):
    """Upload video via Gemini Files API and poll until ACTIVE state."""
    uploaded = client.files.upload(file=video_path)
    deadline = time.time() + timeout_sec
    current = uploaded

    while time.time() < deadline:
        state_obj = getattr(current, "state", None)
        state_name = getattr(state_obj, "name", str(state_obj or "")).upper()
        if state_name == "ACTIVE" or state_name == "":
            return current
        if state_name == "FAILED":
            raise VideoNarratorError(f"Gemini file processing failed for {video_path}")
        time.sleep(1.5)
        current = client.files.get(name=uploaded.name)

    raise VideoNarratorError(f"Timed out waiting for Gemini file {uploaded.name} to become ACTIVE.")


def analyze_video_with_gemini(
    client: genai.Client,
    montage_raw_path: str,
    plan: list[dict[str, Any]],
    mode: str,
    category: str,
    recent_titles: list[str],
    temp_dir: str,
    run_id: str,
    target_clips: int = 10,
    topic: dict[str, Any] | None = None,
    learning_text: str | None = None,
    length_variant: str = "short",
    blocked_title_patterns: dict[str, str] | None = None,
    revision_note: str = "",
) -> tuple[dict[str, Any], str]:
    """
    Have Gemini Vision watch `montage_raw_path` using:
      1) Files API upload (with guaranteed cleanup in `finally`),
      2) Inline video bytes fallback,
      3) Timestamped JPEG frame-strip fallback.
    """
    prompt = _build_vision_prompt(plan, mode, category, recent_titles, target_clips=target_clips,
                                  topic=topic, learning_text=learning_text, length_variant=length_variant,
                                  blocked_title_patterns=blocked_title_patterns, revision_note=revision_note)
    spec = LENGTH_VARIANTS.get(length_variant, LENGTH_VARIANTS["short"])
    candidate_count = len(plan)
    expected_count = min(target_clips, candidate_count)
    min_selected = min(spec["beats"][0], candidate_count)
    max_selected = min(target_clips, candidate_count)
    errors: list[str] = []

    call_budget = {"calls": 0, "json_errors": 0}

    def _vision(builder):
        return _call_vision_with_failover(
            client,
            contents_builder=builder,
            expected_count=expected_count,
            fallback_category=category,
            candidate_count=candidate_count,
            min_selected=min_selected,
            max_selected=max_selected,
            call_budget=call_budget,
        )

    def _stop(exc: Exception) -> bool:
        # billing / budget -> skip the slot; invalid JSON twice or call limit -> stop, more paths only cost money
        return isinstance(exc, VideoNarratorError) and ("chybny JSON" in str(exc) or "Vision volani" in str(exc))

    # Tier 1: inline video bytes (the 360p montage is a few MB; works with the free and the paid key alike)
    file_size = os.path.getsize(montage_raw_path)
    if file_size <= MAX_INLINE_VIDEO_BYTES:
        try:
            with open(montage_raw_path, "rb") as fh:
                video_bytes = fh.read()
            return _vision(lambda: [types.Part.from_bytes(data=video_bytes, mime_type="video/mp4"), prompt])
        except Exception as exc:
            if isinstance(exc, BillingExhaustedError) or is_billing_exhausted(str(exc)):
                raise BillingExhaustedError(str(exc)[:300])
            if _stop(exc):
                raise
            errors.append(f"inline_video: {exc}")
    else:
        # Tier 2: Files API upload, only for a montage too big to send inline
        uploaded_file = None
        try:
            uploaded_file = _upload_and_wait_active(client, montage_raw_path, timeout_sec=60.0)
            return _vision(lambda: [uploaded_file, prompt])
        except Exception as exc:
            if isinstance(exc, BillingExhaustedError) or is_billing_exhausted(str(exc)):
                raise BillingExhaustedError(str(exc)[:300])
            if _stop(exc):
                raise
            errors.append(f"files_upload: {exc}")
        finally:
            if uploaded_file is not None and getattr(uploaded_file, "name", None):
                try:
                    client.files.delete(name=uploaded_file.name)
                except Exception:
                    pass

    # Tier 3: Timestamped frame-strip fallback
    frame_records: list[tuple[int, str, float]] = []
    try:
        frame_records = _extract_frame_strip(montage_raw_path, plan, temp_dir, run_id)
        if not frame_records:
            raise VideoNarratorError("No frames extracted for frame-strip fallback.")

        frame_parts: list[Any] = []
        for seg_idx, jpg_path, ts in frame_records:
            with open(jpg_path, "rb") as fh:
                img_bytes = fh.read()
            frame_parts.append(f"[Clip {seg_idx} @ {ts:.2f}s]")
            frame_parts.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))
        frame_parts.append(prompt)

        return _vision(lambda: frame_parts)
    except Exception as exc:
        if isinstance(exc, BillingExhaustedError) or is_billing_exhausted(str(exc)):
            raise BillingExhaustedError(str(exc)[:300])
        errors.append(f"frame_strip: {exc}")
    finally:
        for _, jpg_path, _ in frame_records:
            try:
                if os.path.exists(jpg_path):
                    os.remove(jpg_path)
            except OSError:
                pass

    raise VideoNarratorError("All Gemini Vision watch/fallback paths failed: " + " | ".join(errors))


def _synthesize_edge_tts(text: str, out_path: str) -> None:
    """Synthesize speech using Edge-TTS safely from sync or async caller contexts."""
    import edge_tts

    async def _run():
        communicate = edge_tts.Communicate(text, EDGE_FALLBACK_VOICE, rate=EDGE_FALLBACK_RATE)
        await communicate.save(out_path)

    try:
        asyncio.get_running_loop()
        # Running inside an active event loop: run in a dedicated worker thread
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: asyncio.run(_run())).result(timeout=45)
    except RuntimeError:
        asyncio.run(_run())


def _is_encoded_audio_header(raw_audio_path: str) -> bool:
    """Detect common audio container magic bytes to avoid running FFmpeg twice on raw PCM."""
    try:
        with open(raw_audio_path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return True
    if head.startswith((b"RIFF", b"ID3", b"OggS", b"fLaC")):
        return True
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return True  # MP3 / ADTS frame sync
    return False


def _normalize_audio_to_frame_aligned_wav(raw_audio_path: str, wav_out_path: str) -> float:
    """
    Convert encoded audio or raw Gemini PCM (s16le 24kHz mono) into 44.1 kHz
    mono 16-bit WAV padded to an exact multiple of SAMPLES_PER_FRAME (1470).
    Returns exact duration in seconds.
    """
    is_encoded = _is_encoded_audio_header(raw_audio_path)
    if is_encoded:
        cmd = [
            FFMPEG_BIN, "-y", "-nostdin",
            "-i", raw_audio_path,
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
            wav_out_path,
        ]
    else:
        cmd = [
            FFMPEG_BIN, "-y", "-nostdin",
            "-f", "s16le", "-ar", "24000", "-ac", "1",
            "-i", raw_audio_path,
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
            wav_out_path,
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        fallback_cmd = (
            [
                FFMPEG_BIN, "-y", "-nostdin",
                "-f", "s16le", "-ar", "24000", "-ac", "1",
                "-i", raw_audio_path,
                "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
                wav_out_path,
            ]
            if is_encoded
            else [
                FFMPEG_BIN, "-y", "-nostdin",
                "-i", raw_audio_path,
                "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
                wav_out_path,
            ]
        )
        res_fb = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=30)
        if res_fb.returncode != 0:
            raise VideoNarratorError(f"FFmpeg audio normalization failed: {(res_fb.stderr or '')[-400:]}")

    with wave.open(wav_out_path, "rb") as w_in:
        params = w_in.getparams()
        frames = w_in.readframes(params.nframes)

    if params.nframes <= 0:
        raise VideoNarratorError(f"Normalized segment audio is empty: {wav_out_path}")

    rem = params.nframes % SAMPLES_PER_FRAME
    if rem != 0:
        pad_samples = SAMPLES_PER_FRAME - rem
        frames = frames + (b"\x00\x00" * pad_samples)
        with wave.open(wav_out_path, "wb") as w_out:
            w_out.setnchannels(1)
            w_out.setsampwidth(2)
            w_out.setframerate(SAMPLE_RATE)
            w_out.writeframes(frames)

    total_samples = len(frames) // 2
    return total_samples / float(SAMPLE_RATE)


def _trim_edge_silence(wav_path: str, keep_sec: float = 0.04) -> float:
    """
    Remove leading/trailing silence that TTS engines add to every segment.
    Each Short has 8-10 segments, so untrimmed padding adds 2-4s of dead air at the cuts.
    Keeps `keep_sec` of breathing room on each side and re-pads to frame alignment.
    """
    tmp_path = f"{wav_path}.trim.wav"
    trim_filter = (
        f"silenceremove=start_periods=1:start_threshold=-45dB:start_silence={keep_sec},"
        "areverse,"
        f"silenceremove=start_periods=1:start_threshold=-45dB:start_silence={keep_sec},"
        "areverse"
    )
    try:
        res = subprocess.run(
            [FFMPEG_BIN, "-y", "-nostdin", "-i", wav_path, "-af", trim_filter,
             "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", tmp_path],
            capture_output=True, text=True, timeout=30,
        )
        # Only accept the trimmed result if something meaningful is left (guards against over-trimming)
        if res.returncode == 0 and os.path.isfile(tmp_path) and probe_media_duration(tmp_path) >= 0.4:
            return _normalize_audio_to_frame_aligned_wav(tmp_path, wav_path)
    except Exception:
        pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return probe_media_duration(wav_path)


def _gemini_tts_bytes(client: Any, text: str, voice: str = "Orion", timeout_ms: int = 30000) -> bytes | None:
    """Gemini TTS for one line (or the whole script). Returns raw audio bytes, or None (-> Edge-TTS)."""
    if client is None:
        return None
    from gemini_client import make_client
    tts_client = make_client(http_options=types.HttpOptions(api_version="v1alpha", timeout=timeout_ms))
    for model_name in TTS_MODELS:
        for attempt in range(1, 3):
            try:
                res = tts_client.models.generate_content(
                    model=model_name,
                    contents=text,
                    config=types.GenerateContentConfig(
                        response_modalities=["AUDIO"],
                        speech_config=types.SpeechConfig(
                            voice_config=types.VoiceConfig(
                                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
                            )
                        ),
                        http_options=types.HttpOptions(timeout=timeout_ms),
                    ),
                )
                for cand in (res.candidates or []) if res else []:
                    if not cand.content or not cand.content.parts:
                        continue
                    for part in cand.content.parts:
                        if part.inline_data and part.inline_data.data:
                            return part.inline_data.data
                break  # answered without audio: try the next model
            except Exception as exc:
                err = str(exc).lower()
                if is_billing_exhausted(err):
                    return None  # no TTS model can work now -> Edge-TTS
                if "429" in err or "resource_exhausted" in err:
                    time.sleep(2.0 * attempt)
                    continue
                if "503" in err or "unavailable" in err:
                    time.sleep(1.0)
                break
    return None


def synthesize_script_audio(
    client: Any,
    narrations: list[str],
    temp_dir: str,
    run_id: str,
    voice: str = "Orion",
) -> list[tuple[str, float]] | None:
    """
    ONE Gemini TTS call for the whole script (fewer requests: free-tier daily limits, budget), then split it
    back into beats: Whisper word timestamps + script alignment find where each beat starts, the cut goes in
    the pause between beats. Returns [(wav_path, duration)] per beat, or None -> caller uses per-beat TTS.
    """
    import difflib
    texts = [re.sub(r"\s+", " ", n or "").strip() for n in narrations]
    if not texts or not all(texts):
        return None
    audio = _gemini_tts_bytes(client, "\n".join(texts), voice, timeout_ms=150000)
    if not audio:
        return None
    raw_path = os.path.join(temp_dir, f"{run_id}_script_raw.dat")
    full_wav = os.path.join(temp_dir, f"{run_id}_script.wav")
    out: list[tuple[str, float]] = []
    try:
        with open(raw_path, "wb") as fh:
            fh.write(audio)
        _normalize_audio_to_frame_aligned_wav(raw_path, full_wav)
        from whisper_engine import _norm_word, get_whisper_model
        w_segs, _ = get_whisper_model().transcribe(full_wav, word_timestamps=True, language="en")
        words = [{"s": float(w.start), "e": float(w.end), "n": _norm_word(w.word)}
                 for sg in w_segs for w in (sg.words or []) if _norm_word(w.word)]
        toks = [(b, _norm_word(t)) for b, txt in enumerate(texts) for t in txt.split() if _norm_word(t)]
        if not words or not toks:
            return None
        sm = difflib.SequenceMatcher(a=[t[1] for t in toks], b=[w["n"] for w in words], autojunk=False)
        tok_to_word: dict[int, int] = {}
        for blk in sm.get_matching_blocks():
            for k in range(blk.size):
                tok_to_word[blk.a + k] = blk.b + k
        if len(tok_to_word) < 0.6 * len(toks):
            print(f"      [TTS] zarovnani slabe ({len(tok_to_word)}/{len(toks)} slov) - TTS po beatech.", flush=True)
            return None
        # first whisper word of each beat (estimated from its first matched token)
        starts: list[int] = []
        for b in range(len(texts)):
            idxs = [i for i, t in enumerate(toks) if t[0] == b]
            matched = [(i, tok_to_word[i]) for i in idxs if i in tok_to_word]
            if not matched:
                print(f"      [TTS] beat {b} se nepodarilo najit v audiu - TTS po beatech.", flush=True)
                return None
            i0, w0 = matched[0]
            starts.append(max(0, w0 - (i0 - idxs[0])))
        if any(b <= a for a, b in zip(starts, starts[1:])):
            return None
        total = probe_media_duration(full_wav)
        cuts = [0.0] + [(words[w - 1]["e"] + words[w]["s"]) / 2.0 if w > 0 else words[w]["s"] for w in starts[1:]] \
            + [total]
        for b in range(len(texts)):
            seg_path = os.path.join(temp_dir, f"{run_id}_seg_{b:02d}.wav")
            res = subprocess.run([FFMPEG_BIN, "-y", "-nostdin", "-i", full_wav, "-ss", f"{cuts[b]:.3f}",
                                  "-to", f"{cuts[b + 1]:.3f}", "-ar", str(SAMPLE_RATE), "-ac", "1",
                                  "-c:a", "pcm_s16le", seg_path], capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                return None
            _normalize_audio_to_frame_aligned_wav(seg_path, seg_path + ".n.wav")
            os.replace(seg_path + ".n.wav", seg_path)
            out.append((seg_path, _trim_edge_silence(seg_path)))
            # The TTS sometimes inserts junk (repeats, long gaps) that lands inside one beat (21 s for 7 words).
            n_words = len(texts[b].split())
            if out[-1][1] > 2.0 + 0.7 * n_words:
                print(f"      [TTS] beat {b} je podezrele dlouhy ({out[-1][1]:.1f} s na {n_words} slov) - TTS po beatech.",
                      flush=True)
                return None
        print(f"      [TTS] cely scenar 1 volanim, rozdeleno na {len(out)} beatu.", flush=True)
        return out
    except Exception as exc:
        print(f"      [TTS] jedno volani selhalo ({str(exc)[:120]}) - TTS po beatech.", flush=True)
        return None
    finally:
        for pth in (raw_path, full_wav):
            try:
                os.remove(pth)
            except OSError:
                pass


def synthesize_segment_audio(
    client: genai.Client | None,
    text: str,
    raw_out_path: str,
    wav_out_path: str,
    voice: str = "Orion",
) -> float:
    """Synthesize TTS for one segment (Gemini TTS with Edge-TTS fallback) and normalize to WAV."""
    audio_bytes = _gemini_tts_bytes(client, text, voice)
    if audio_bytes:
        with open(raw_out_path, "wb") as fh:
            fh.write(audio_bytes)
    else:
        _synthesize_edge_tts(text, raw_out_path)

    try:
        _normalize_audio_to_frame_aligned_wav(raw_out_path, wav_out_path)
        return _trim_edge_silence(wav_out_path)
    finally:
        if os.path.exists(raw_out_path):
            try:
                os.remove(raw_out_path)
            except OSError:
                pass


def get_cta_audio(
    client: genai.Client | None,
    temp_dir: str,
    run_id: str,
    voice: str = "Orion",
    history: list[dict] | None = None,
) -> tuple[str, str, float]:
    """
    Fixed like & subscribe outro: (wav_path, text, duration).
    Gemini TTS audio is cached per line in assets/cta/, so after the first few runs it costs nothing.
    Avoids the line used by the previous Short. Edge-TTS fallback audio is used once and never cached
    (it is a different voice).
    """
    last_cta = ""
    for e in reversed(history or []):
        if isinstance(e, dict) and e.get("cta_line"):
            last_cta = str(e["cta_line"])
            break
    lines = [l for l in CTA_LINES if l != last_cta] or list(CTA_LINES)
    text = random.choice(lines)
    os.makedirs(CTA_CACHE_DIR, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48]
    cached = os.path.join(CTA_CACHE_DIR, f"{voice.lower()}_{slug}.wav")
    if os.path.isfile(cached) and os.path.getsize(cached) > 1000:
        return cached, text, probe_media_duration(cached)

    raw_path = os.path.join(temp_dir, f"{run_id}_cta_raw.dat")
    audio_bytes = _gemini_tts_bytes(client, text, voice)
    if audio_bytes:
        with open(raw_path, "wb") as fh:
            fh.write(audio_bytes)
        out_path = cached
    else:
        _synthesize_edge_tts(text, raw_path)
        out_path = os.path.join(temp_dir, f"{run_id}_cta.wav")
    try:
        _normalize_audio_to_frame_aligned_wav(raw_path, out_path)
        dur = _trim_edge_silence(out_path)
    finally:
        if os.path.exists(raw_path):
            try:
                os.remove(raw_path)
            except OSError:
                pass
    return out_path, text, dur


def _fit_wav_to_max_duration(wav_path: str, max_dur: float, max_tempo: float = 1.15,
                             hard_clamp: bool = True) -> float:
    """
    Ensure a frame-aligned 44.1 kHz mono WAV fits within `max_dur` without clip looping.
    Applies mild `atempo` (up to `max_tempo`) first, then frame-aligned clamping if still over.
    """
    cur_dur = probe_media_duration(wav_path)
    if cur_dur <= 0.0:
        return cur_dur

    max_frames = max(1, int(max_dur * FPS))
    aligned_max_dur = max_frames / float(FPS)
    if cur_dur <= aligned_max_dur:
        return cur_dur

    # Step 1: Mild atempo speedup (up to 1.15x) so natural speech fits inside `aligned_max_dur`
    target_dur = max(0.4, aligned_max_dur - 0.04)
    tempo = min(max_tempo, max(1.01, cur_dur / target_dur))
    tmp_tempo_path = f"{wav_path}.atempo.wav"
    try:
        cmd = [
            FFMPEG_BIN, "-y", "-nostdin",
            "-i", wav_path,
            "-filter:a", f"atempo={tempo:.4f}",
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
            tmp_tempo_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0 and os.path.isfile(tmp_tempo_path) and os.path.getsize(tmp_tempo_path) > 44:
            cur_dur = _normalize_audio_to_frame_aligned_wav(tmp_tempo_path, wav_path)
    finally:
        if os.path.exists(tmp_tempo_path):
            try:
                os.remove(tmp_tempo_path)
            except OSError:
                pass

    if cur_dur <= aligned_max_dur or not hard_clamp:
        return cur_dur

    # Step 2: Hard frame-aligned clamp (with gentle 25ms fade-out) so seg_dur <= src_dur is guaranteed
    max_samples = max_frames * SAMPLES_PER_FRAME
    with wave.open(wav_path, "rb") as w_in:
        raw_frames = w_in.readframes(w_in.getnframes())

    pcm = array.array("h")
    pcm.frombytes(raw_frames[: max_samples * 2])
    if len(pcm) > 0:
        fade_samples = min(int(0.025 * SAMPLE_RATE), len(pcm))
        start_fade = len(pcm) - fade_samples
        for i in range(fade_samples):
            gain = 1.0 - ((i + 1) / float(fade_samples))
            pcm[start_fade + i] = int(pcm[start_fade + i] * gain)

    with wave.open(wav_path, "wb") as w_out:
        w_out.setnchannels(1)
        w_out.setsampwidth(2)
        w_out.setframerate(SAMPLE_RATE)
        w_out.writeframes(pcm.tobytes())

    return len(pcm) / float(SAMPLE_RATE)


def concatenate_wav_segments(segment_wavs: list[str], combined_wav_path: str) -> float:
    """Losslessly concatenate normalized 44.1 kHz mono WAV segments into one track."""
    if not segment_wavs:
        raise VideoNarratorError("No audio segments provided for concatenation.")

    all_frames = bytearray()
    for wav_p in segment_wavs:
        with wave.open(wav_p, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SAMPLE_RATE:
                raise VideoNarratorError(f"Unexpected WAV format in {wav_p}")
            all_frames.extend(w.readframes(w.getnframes()))

    with wave.open(combined_wav_path, "wb") as w_out:
        w_out.setnchannels(1)
        w_out.setsampwidth(2)
        w_out.setframerate(SAMPLE_RATE)
        w_out.writeframes(bytes(all_frames))

    total_samples = len(all_frames) // 2
    return total_samples / float(SAMPLE_RATE)


PUNCH_IN_MIN_SEC = 3.4   # beats at least this long get a mid-beat punch-in zoom
PUNCH_IN_SCALE = 1.14


def _even(x: float) -> int:
    n = int(round(x))
    return n if n % 2 == 0 else n + 1


def render_synced_video(segments: list[dict[str, Any]], synced_video_path: str) -> str:
    """
    Render silent 1080x1920 @ 30fps yuv420p video where each clip i is locked
    frame-accurately to `segments[i]["duration"]`.
    """
    if not segments:
        raise VideoNarratorError("No segments provided to render synced video.")

    inputs: list[str] = []
    filters: list[str] = []
    concat_labels: list[str] = []

    for idx, seg in enumerate(segments):
        target_dur = float(seg["duration"])
        target_frames = max(1, round(target_dur * FPS))
        src_dur = float(seg["src_dur"])
        start_trim = float(seg.get("start_trim", 0.0))
        effect = seg.get("effect", "normal")

        # Never loop clips (-stream_loop is forbidden). Fit cleanly within `src_dur`,
        # using mild slowdown + end-frame hold only if a direct caller passes target_dur > src_dur.
        if effect == "breakdown_slowmo":
            if src_dur * 1.25 >= target_dur:
                speed_factor = 1.25
                needed_src = target_dur / speed_factor
            else:
                speed_factor = min(1.35, max(1.0, target_dur / max(0.1, src_dur)))
                needed_src = src_dur
        elif src_dur >= target_dur:
            speed_factor = 1.0
            needed_src = target_dur
        else:
            speed_factor = min(1.35, target_dur / max(0.1, src_dur))
            needed_src = src_dur

        if src_dur - start_trim >= needed_src + 0.02:
            eff_trim = start_trim
        else:
            eff_trim = max(0.0, src_dur - needed_src)

        if eff_trim > 0.05:
            inputs.extend(["-ss", f"{eff_trim:.4f}", "-i", seg["clip_path"]])
        else:
            inputs.extend(["-i", seg["clip_path"]])

        pad_dur = max(0.35, target_dur - (src_dur - eff_trim) * speed_factor + 0.25)

        if effect == "breakdown_slowmo":
            scale_crop = (
                f"scale=1404:2496:force_original_aspect_ratio=increase,"
                f"crop={TARGET_WIDTH}:{TARGET_HEIGHT}:(in_w-out_w)/2:(in_h-out_h)/2,setsar=1"
            )
        elif effect == "zoom":
            scale_crop = (
                f"scale=1242:2208:force_original_aspect_ratio=increase,"
                f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},setsar=1"
            )
        else:
            scale_crop = (
                f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},setsar=1"
            )

        base_chain = (
            f"[{idx}:v]setpts={speed_factor:.6f}*(PTS-STARTPTS),"
            f"fps={FPS},tpad=stop_mode=clone:stop_duration={pad_dur:.3f},"
            f"trim=start_frame=0:end_frame={target_frames},setpts=PTS-STARTPTS,"
            f"{sub_crop_filter(seg.get('sub_crop'))}{scale_crop},format=yuv420p"
        )
        punch_at = int(round(target_frames * 0.55))
        if effect != "breakdown_slowmo" and target_dur >= PUNCH_IN_MIN_SEC and punch_at >= FPS:
            # Long beat: punch-in zoom ~halfway through keeps a visual change every ~2 s without a new clip.
            pw, ph = _even(TARGET_WIDTH * PUNCH_IN_SCALE), _even(TARGET_HEIGHT * PUNCH_IN_SCALE)
            filters.append(
                f"{base_chain},split=2[p{idx}a][p{idx}b];"
                f"[p{idx}a]trim=end_frame={punch_at},setpts=PTS-STARTPTS[p{idx}c];"
                f"[p{idx}b]trim=start_frame={punch_at},setpts=PTS-STARTPTS,"
                f"scale={pw}:{ph},crop={TARGET_WIDTH}:{TARGET_HEIGHT},setsar=1[p{idx}d];"
                f"[p{idx}c][p{idx}d]concat=n=2:v=1:a=0,format=yuv420p[v{idx}]"
            )
        else:
            filters.append(f"{base_chain}[v{idx}]")
        concat_labels.append(f"[v{idx}]")

    filters.append(f"{''.join(concat_labels)}concat=n={len(segments)}:v=1:a=0[vout]")

    cmd = [
        FFMPEG_BIN, "-y", "-nostdin",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        synced_video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0 or not os.path.isfile(synced_video_path) or os.path.getsize(synced_video_path) < 10_000:
        raise VideoNarratorError(f"FFmpeg synced video render failed: {(res.stderr or '')[-600:]}")

    return synced_video_path


def create_narrated_video_sequence(
    broll_dir: str,
    temp_dir: str,
    mode: str = "auto",
    history: list[dict] | None = None,
    category: str | None = None,
    voice: str = "Orion",
    api_key: str | None = None,
    target_clips: int | None = None,
    topic: dict[str, Any] | None = None,
    learning_text: str | None = None,
    length_variant: str = "short",
) -> dict[str, Any]:
    """
    Execute the full Video-First (Watch-Then-Narrate) pipeline:
    1) Select B-roll clips avoiding history repeats and assemble silent `montage_raw.mp4`.
    2) Have Gemini Vision watch `montage_raw.mp4` and generate 1:1 segmented commentary.
    3) Synthesize per-segment TTS voiceover and frame-lock each clip to its segment audio.
    """
    os.makedirs(temp_dir, exist_ok=True)
    resolved_key = _load_api_key(api_key=api_key, broll_dir=broll_dir)
    from gemini_client import make_client
    client = make_client(resolved_key)  # free key first, paid on 429, spend tracked in costs.json

    run_id = f"vn_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    montage_raw_path = os.path.join(temp_dir, f"{run_id}_montage_raw.mp4")
    combined_audio_path = os.path.join(temp_dir, f"{run_id}_voice.wav")
    synced_video_path = os.path.join(temp_dir, f"{run_id}_synced.mp4")

    if length_variant not in LENGTH_VARIANTS:
        length_variant = "short"
    spec = LENGTH_VARIANTS[length_variant]
    if target_clips is None:
        target_clips = spec["beats"][1]

    # 1. Discover clips & build raw silent montage (more candidates than beats so the Director can pick cohesive ones)
    print(f"   [VN 1/5] 📂 Skenuji knihovnu B-roll a vybírám neokoukané klipy (varianta {length_variant.upper()}, {spec['total_label']})...", flush=True)
    clips = discover_broll_clips(broll_dir, probe_all=False)
    candidate_clips = min(len(clips), max(target_clips + 10, spec["candidates"]))
    if topic and not category:
        category = topic.get("category")
    effective_mode, selected_category, plan = select_clip_sequence(
        clips=clips,
        mode=mode,
        category=category,
        target_clips=target_clips,
        history=history,
        candidate_clips=candidate_clips,
        keywords=(topic or {}).get("visual_keywords"),
    )

    # Probe exact durations only for the selected clips in `plan` (0.2s vs 25s for 350 clips)
    probed_cache: dict[str, float] = {}
    cursor = 0.0
    for item in plan:
        cp = item["clip_path"]
        if cp not in probed_cache:
            probed_cache[cp] = probe_media_duration(cp)
        real_dur = max(1.0, probed_cache[cp])
        item["src_dur"] = real_dur
        if item["start_trim"] >= real_dur - 1.0:
            item["start_trim"] = max(0.0, round(real_dur - 2.2, 2))
        avail = max(1.0, real_dur - item["start_trim"])
        per_clip_preview = _preview_seconds(len(plan))
        preview_dur = round(min(per_clip_preview, avail), 3)
        item["preview_start"] = round(cursor, 3)
        item["raw_start"] = item["preview_start"]
        item["preview_dur"] = preview_dur
        cursor += preview_dur
        item["preview_end"] = round(cursor, 3)
        item["raw_end"] = item["preview_end"]

    print(
        f"   [VN 2/5] 🎞️ Renderuji tichou montáž ({len(plan)} klipů z {len(clips)} dostupných, režim {effective_mode.upper()}, kategorie {selected_category.upper()})...",
        flush=True,
    )
    render_raw_montage(plan, montage_raw_path)

    # 2. Gemini Vision watches the assembled montage & writes 1:1 segmented script
    print("   [VN 3/5] 👁️ Nahrávám tiché video na Gemini Vision, AI ho sleduje a píše komentář...", flush=True)
    _, recent_titles, _ = _extract_recent_history(history)
    # Brightness/sharpness for the candidates (newly harvested clips may not be measured yet; local ffmpeg, free).
    if any(p_.get("luma") is None for p_ in plan):
        _fill_quality(broll_dir, names=[p_["clip_name"] for p_ in plan])
        q_idx = _load_clip_index(broll_dir) or {}
        for p_ in plan:
            q_ = q_idx.get(p_["clip_name"], {})
            p_["luma"], p_["sharp"] = q_.get("luma"), q_.get("sharp")
    blocked_patterns = recent_title_patterns(history)
    # Script review BEFORE any TTS money is spent: score < 7 or a broken hard rule -> regenerate (max 2x),
    # with the editor's problems fed back to the scriptwriter. The best draft wins if none passes.
    best: tuple[Any, ...] | None = None

    def _vision_draft(tp: Any, tag: str, note: str = "") -> tuple[dict[str, Any], str]:
        return analyze_video_with_gemini(
            client=client, montage_raw_path=montage_raw_path, plan=plan, mode=effective_mode,
            category=selected_category, recent_titles=recent_titles, temp_dir=temp_dir, run_id=f"{run_id}_{tag}",
            target_clips=target_clips, topic=tp, learning_text=learning_text, length_variant=length_variant,
            blocked_title_patterns=blocked_patterns, revision_note=note)

    def _consider(draft: dict[str, Any], model: str, tp: Any = None) -> dict[str, Any]:
        nonlocal best
        rv = review_script(client, draft, plan, tp if tp is not None else topic, selected_category, length_variant)
        rank = (rv["ok"], not rv["hard"], rv["score"])
        if best is None or rank > best[0]:
            best = (rank, draft, model, rv)
        return rv

    # 1 Vision draft, then up to SCRIPT_REVIEW_RETRIES targeted text-only repairs of the best draft (Dec 2-3:
    # full regenerations from a problem list scored 4 -> 5 -> 5 and two slots were skipped).
    draft, draft_model = _vision_draft(topic, "r0")
    review = _consider(draft, draft_model)
    for attempt in range(SCRIPT_REVIEW_RETRIES):
        if review["ok"]:
            break
        print(f"   [Kontrola] scenar neprosel (pokus {attempt + 1}/{1 + SCRIPT_REVIEW_RETRIES}) - cilena oprava.",
              flush=True)
        _, base_draft, base_model, base_review = best
        fixed = repair_script(client, base_draft, base_review, plan, topic, selected_category, length_variant,
                              target_clips)
        if fixed is None:
            break
        review = _consider(fixed, base_model)
    # Last resort: one fresh Vision draft with NO fixed topic - the writer finds the story the clips really show
    # (Dec 3: "Banshee showroom" trend could not be shown by any clip, a watch_closely version of it failed too).
    if not best[3]["ok"] and isinstance(topic, dict):
        print("   [Kontrola] posledni pokus: novy scenar bez pevneho tematu (pribeh z toho, co klipy ukazuji).",
              flush=True)
        vis_topic = {"topic": f"whatever ONE {selected_category} topic these clips show best", "angle": "watch_closely",
                     "category": selected_category, "facts": [], "hook_fact": None, "source": "pool"}
        try:
            d_, m_ = _vision_draft(vis_topic, "rv")
            _consider(d_, m_, vis_topic)
        except Exception as exc:
            if isinstance(exc, BillingExhaustedError) or is_billing_exhausted(str(exc)):
                raise
            print(f"   [Kontrola] posledni pokus selhal: {str(exc)[:120]}", flush=True)
    _, vision_data, model_used, final_review = best
    if not final_review["ok"]:
        print(f"   [Kontrola] ani po opravach scenar neprosel; beru nejlepsi verzi "
              f"(skore {final_review['score']}).", flush=True)
    vision_data["title"] = ensure_fresh_title(
        client, vision_data.get("title", ""), history,
        topic_hint=str((topic or {}).get("topic") or "") if isinstance(topic, dict) else "")
    vision_data["description"] = clean_public_text(vision_data.get("description", "")) or \
        "Look closely at every GTA 6 detail in this clip! What caught your eye first?"

    selected_indices = vision_data.get("selected_indices") or list(range(min(target_clips, len(plan))))
    # Guard (Dec 3: the same clip in beats 0 and 2 of one Short): move a repeated beat to the most similar
    # unused, not dark/blurry candidate. Free, deterministic; the review normally fixes it before this.
    selected_indices = list(selected_indices)
    for i_, j_ in repeated_beats([plan[i] for i in selected_indices]):
        rep_clip = plan[selected_indices[i_]]
        in_use = {plan[k]["clip_name"] for k in selected_indices}
        spare = [c for c in plan if c["clip_name"] not in in_use and not _is_low_quality(c)]
        if not spare:
            break
        want = set(re.findall(r"[a-z]{4,}", str(rep_clip.get("desc", "")).lower()))
        best_c = max(spare, key=lambda c: (c.get("category") == rep_clip.get("category"),
                                           len(want & set(re.findall(r"[a-z]{4,}", str(c.get("desc", "")).lower())))))
        print(f"   [Klipy] beat {i_} opakoval klip z beatu {j_} -> {best_c['clip_name']}", flush=True)
        selected_indices[i_] = best_c["index"]
        segs_ = vision_data.get("segments") or []
        if i_ < len(segs_) and best_c.get("desc"):
            segs_[i_]["visual_summary"] = best_c["desc"]
    vision_data["selected_indices"] = selected_indices
    chosen_plan = [plan[i] for i in selected_indices]
    # Guard (8 beats on ONE clip flopped): never render a Short that is mostly one clip.
    n_unique = len({p_["clip_name"] for p_ in chosen_plan})
    min_unique = max(4, (len(chosen_plan) + 1) // 2)
    if n_unique < min_unique:
        raise LowClipVarietyError(
            f"jen {n_unique} ruznych klipu na {len(chosen_plan)} beatu (minimum {min_unique}, rezim {effective_mode})")
    # Last resort: the final beat is still on a dark / blurry clip -> best bright, sharp unused candidate
    # (same category first). The payoff must never play over a black or smeared picture.
    if chosen_plan and _is_low_quality(chosen_plan[-1]):
        used_now = {c["clip_name"] for c in chosen_plan}
        last_cat = chosen_plan[-1].get("category")
        repl = sorted((c for c in plan if c["clip_name"] not in used_now and not _is_low_quality(c)),
                      key=lambda c: (c.get("category") != last_cat, -_quality_score(c)))
        if repl:
            print(f"   [Konec] posledni beat byl na tmavem/rozmazanem klipu {chosen_plan[-1]['clip_name']} "
                  f"-> {repl[0]['clip_name']}", flush=True)
            chosen_plan[-1] = dict(repl[0])

    # 3. Synthesize TTS per segment, align cleanly to <= src_dur, and build frame-accurate timelines
    segments: list[dict[str, Any]] = []
    segment_wavs: list[str] = []
    timeline_cursor = 0.0

    print(f"   [VN 4/5] 🗣️ Generuji dabing celeho scenare ({len(chosen_plan)} beatu, 1 TTS volani)...", flush=True)
    script_audio = synthesize_script_audio(
        client, [vision_data["segments"][i]["narration"] for i in range(len(chosen_plan))],
        temp_dir, run_id, voice=voice)

    for idx, plan_item in enumerate(chosen_plan):
        v_seg = vision_data["segments"][idx]
        raw_seg_path = os.path.join(temp_dir, f"{run_id}_seg_{idx:02d}_raw.dat")
        wav_seg_path = os.path.join(temp_dir, f"{run_id}_seg_{idx:02d}.wav")

        if script_audio:
            wav_seg_path, seg_dur = script_audio[idx]
        else:
            print(f"   [VN 4/5] 🗣️ Generuji dabing pro segment {idx + 1}/{len(chosen_plan)}...", flush=True)
            seg_dur = synthesize_segment_audio(
                client=client,
                text=v_seg["narration"],
                raw_out_path=raw_seg_path,
                wav_out_path=wav_seg_path,
                voice=voice,
            )
        # Never cut speech. If the beat is longer than the clip: use the whole clip, then let
        # render_synced_video slow the picture down (<= 1.35x) / hold the last frame. Only a very long beat
        # gets a mild atempo (<= 1.12x) so the picture does not freeze for long.
        max_clip_dur = max(1.0, float(plan_item["src_dur"]) - float(plan_item.get("start_trim", 0.0)))
        if seg_dur > max_clip_dur - 0.1:
            if plan_item.get("start_trim", 0.0) > 0.0:
                plan_item["start_trim"] = 0.0
                max_clip_dur = float(plan_item["src_dur"])
            if seg_dur > max_clip_dur * 1.3:
                seg_dur = _fit_wav_to_max_duration(wav_seg_path, max_dur=max_clip_dur * 1.3,
                                                   max_tempo=1.12, hard_clamp=False)

        start_t = round(timeline_cursor, 6)
        end_t = round(timeline_cursor + seg_dur, 6)
        timeline_cursor = end_t

        segment_wavs.append(wav_seg_path)
        segments.append({
            "index": idx,
            "clip_path": plan_item["clip_path"],
            "clip_name": plan_item["clip_name"],
            "src_dur": plan_item["src_dur"],
            "start_trim": plan_item["start_trim"],
            "effect": plan_item["effect"],
            "sub_crop": plan_item.get("sub_crop"),
            "visual_summary": v_seg["visual_summary"],
            "narration": v_seg["narration"],
            "start_time": start_t,
            "end_time": end_t,
            "duration": round(seg_dur, 6),
            "audio_path": wav_seg_path,
        })

    # Fixed like & subscribe outro on a fresh candidate clip (cached TTS, never written by the scriptwriter).
    # Off by default (SPOKEN_CTA_OUTRO): the last beat then carries the CTA badge and the Short loops.
    if not SPOKEN_CTA_OUTRO and segments:
        segments[-1]["cta_badge"] = True
        cta_text = CTA_BADGE_LINE
    else:
        cta_wav, cta_text, cta_dur = get_cta_audio(client, temp_dir, run_id, voice=voice, history=history)
        # CTA over the best-looking clip of this video (brightest + sharpest), not the one that just played.
        last_name = chosen_plan[-1]["clip_name"] if chosen_plan else ""
        cta_pool = [c for c in chosen_plan if c["clip_name"] != last_name] or chosen_plan
        cta_clip = max(cta_pool, key=_quality_score)
        segment_wavs.append(cta_wav)
        segments.append({
            "index": len(segments),
            "clip_path": cta_clip["clip_path"],
            "clip_name": cta_clip["clip_name"],
            "src_dur": cta_clip["src_dur"],
            "start_trim": 0.0,
            "effect": "zoom",
            "sub_crop": cta_clip.get("sub_crop"),
            "visual_summary": "CTA outro",
            "narration": cta_text,
            "start_time": round(timeline_cursor, 6),
            "end_time": round(timeline_cursor + cta_dur, 6),
            "duration": round(cta_dur, 6),
            "audio_path": cta_wav,
            "is_cta": True,
        })
        timeline_cursor += cta_dur

    total_duration = round(concatenate_wav_segments(segment_wavs, combined_audio_path), 6)

    # 4. Render frame-locked silent video matching every segment duration
    print(f"   [VN 5/5] 🔒 Skládám finální frame-locked video ({total_duration:.1f}s)...", flush=True)
    render_synced_video(segments, synced_video_path)

    cut_timestamps = [round(seg["end_time"], 4) for seg in segments[:-1]]
    used_clips = list(dict.fromkeys(seg["clip_name"] for seg in segments))
    full_script = " ".join(seg["narration"] for seg in segments).strip()

    return {
        "title": vision_data["title"],
        "hook_text": vision_data.get("hook_text", ""),
        "description": vision_data["description"],
        "category": vision_data["category"],
        "mode": effective_mode,
        "script": full_script,
        "synced_video_path": synced_video_path,
        "audio_path": combined_audio_path,
        "montage_raw_path": montage_raw_path,
        "total_duration": total_duration,
        "cut_timestamps": cut_timestamps,
        "used_clips": used_clips,
        "model_used": model_used,
        "segments": segments,
        "hook_line": segments[0]["narration"] if segments else "",
        "topic": topic,
        "length_variant": length_variant,
        "review": {"ok": final_review["ok"], "score": final_review["score"],
                   "scored_by_model": final_review.get("scored_by_model", False),
                   "problems": final_review["problems"]},
        "cta_line": cta_text,
    }
