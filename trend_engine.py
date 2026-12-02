#!/usr/bin/env python3
"""
trend_engine.py - picks WHAT the next Short is about, before any clips are chosen.

Sources (best first):
  1. Live GTA 6 trends: Gemini + Google Search grounding finds what players are talking about in the
     last ~72h (discoveries, easter eggs, tips, patches, GTA 5 vs 6 changes). Cached for 12h in trends.json,
     so this costs ~2 Gemini requests per day.
  2. Evergreen topic pool (TOPIC_POOL below): always available, no facts invented, the script sticks
     to what is visible in the clips.

The choice is weighted by what worked on the channel (analytics_engine.py) and never repeats a topic
that was used recently.

CLI (manual check):  venv/bin/python3 trend_engine.py --refresh
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
TRENDS_FILE = BASE_DIR / "trends.json"
TRENDS_TTL_SEC = 12 * 3600
VALID_CATEGORIES = ("cars", "police", "water", "heist", "city")

# How each Short is framed. The vision prompt turns these into concrete script instructions.
ANGLES: dict[str, str] = {
    "gta5_vs_6": (
        "GTA 5 vs GTA 6: open with a concrete GTA 5 habit or feature every player remembers, then show what is "
        "different in GTA 6 (e.g. 'In GTA 5 you carried 20 guns. In GTA 6...'). Only use differences that are "
        "visible in the clips or listed in the facts."
    ),
    "stop_doing": (
        "Warning: hook 'Stop doing X in GTA 6' / 'Never do X in GTA 6', then show the better way step by step."
    ),
    "did_you_know": (
        "Hidden detail: 'Most players never noticed this...' and reveal details visible on screen, one per beat."
    ),
    "top3": (
        "Countdown: three quick tips or details, say 'Number 3', 'Number 2', 'Number 1' at the start of the beats "
        "that introduce them; the best one last."
    ),
    "watch_closely": (
        "Visual directive: 'Watch the X in this clip...' and point out what happens on screen beat by beat."
    ),
    "news": (
        "Trending discovery: 'GTA 6 players just found...' - present the discovery from the facts, then why it "
        "matters to the viewer."
    ),
}

# Evergreen topics: no facts, the script describes what the clips show. Broad pillars did best on the channel.
TOPIC_POOL: list[dict[str, Any]] = [
    # cars
    {"topic": "How GTA 6 driving feels compared to GTA 5", "category": "cars", "angle": "gta5_vs_6",
     "visual_keywords": ["driving", "car", "drift", "suspension", "crash"]},
    {"topic": "Mistakes players make while driving fast in Vice City", "category": "cars", "angle": "stop_doing",
     "visual_keywords": ["speeding", "traffic", "crash", "highway"]},
    {"topic": "Car crash damage details", "category": "cars", "angle": "watch_closely",
     "visual_keywords": ["crash", "damage", "collision", "car"]},
    {"topic": "Motorbikes and sports cars in Vice City", "category": "cars", "angle": "did_you_know",
     "visual_keywords": ["motorcycle", "bike", "sports car", "supercar"]},
    {"topic": "Three driving details most players miss", "category": "cars", "angle": "top3",
     "visual_keywords": ["car", "interior", "headlights", "road"]},
    {"topic": "Night driving through neon Vice City", "category": "cars", "angle": "watch_closely",
     "visual_keywords": ["night", "neon", "driving", "city lights"]},
    # police
    {"topic": "How GTA 6 police chases differ from GTA 5", "category": "police", "angle": "gta5_vs_6",
     "visual_keywords": ["police", "chase", "siren", "cop car"]},
    {"topic": "What not to do when cops are chasing you", "category": "police", "angle": "stop_doing",
     "visual_keywords": ["police", "chase", "pursuit", "roadblock"]},
    {"topic": "Police helicopters and roadblocks", "category": "police", "angle": "watch_closely",
     "visual_keywords": ["helicopter", "roadblock", "police", "spotlight"]},
    {"topic": "Three police details most players miss", "category": "police", "angle": "top3",
     "visual_keywords": ["police", "officer", "arrest", "siren"]},
    {"topic": "How the wanted level escalates", "category": "police", "angle": "did_you_know",
     "visual_keywords": ["wanted", "police", "swat", "chase"]},
    # heist / combat
    {"topic": "How GTA 6 robberies differ from GTA 5", "category": "heist", "angle": "gta5_vs_6",
     "visual_keywords": ["robbery", "store", "heist", "mask", "gun"]},
    {"topic": "Shootout mistakes that get you killed", "category": "heist", "angle": "stop_doing",
     "visual_keywords": ["shootout", "gunfight", "cover", "aiming"]},
    {"topic": "Weapons and how you carry them now", "category": "heist", "angle": "gta5_vs_6",
     "visual_keywords": ["weapon", "gun", "rifle", "trunk", "aiming"]},
    {"topic": "Three combat details most players miss", "category": "heist", "angle": "top3",
     "visual_keywords": ["combat", "gun", "reload", "cover"]},
    {"topic": "What happens during a store robbery", "category": "heist", "angle": "watch_closely",
     "visual_keywords": ["store", "robbery", "cashier", "register"]},
    {"topic": "Explosions and destruction details", "category": "heist", "angle": "watch_closely",
     "visual_keywords": ["explosion", "fire", "destruction", "blast"]},
    # water / wildlife
    {"topic": "Everglades wildlife you should avoid", "category": "water", "angle": "stop_doing",
     "visual_keywords": ["alligator", "swamp", "everglades", "wildlife"]},
    {"topic": "Boats and water physics compared to GTA 5", "category": "water", "angle": "gta5_vs_6",
     "visual_keywords": ["boat", "water", "waves", "jet ski"]},
    {"topic": "Three things hiding in Leonida's swamps", "category": "water", "angle": "top3",
     "visual_keywords": ["swamp", "airboat", "everglades", "marsh"]},
    {"topic": "Beaches and ocean details in Vice City", "category": "water", "angle": "did_you_know",
     "visual_keywords": ["beach", "ocean", "waves", "sand"]},
    {"topic": "Storms and weather on the water", "category": "water", "angle": "watch_closely",
     "visual_keywords": ["storm", "rain", "weather", "waves"]},
    # city / world
    {"topic": "How alive Vice City feels compared to Los Santos", "category": "city", "angle": "gta5_vs_6",
     "visual_keywords": ["pedestrians", "street", "crowd", "city"]},
    {"topic": "NPC reactions most players never notice", "category": "city", "angle": "did_you_know",
     "visual_keywords": ["npc", "pedestrian", "reaction", "crowd"]},
    {"topic": "Three Vice City details most players miss", "category": "city", "angle": "top3",
     "visual_keywords": ["street", "shop", "neon", "building"]},
    {"topic": "Interiors you can walk into", "category": "city", "angle": "watch_closely",
     "visual_keywords": ["interior", "shop", "club", "mall", "motel"]},
    {"topic": "Things not to do in a crowded Vice City street", "category": "city", "angle": "stop_doing",
     "visual_keywords": ["crowd", "street", "pedestrians", "police"]},
    {"topic": "Nightlife and clubs in Vice City", "category": "city", "angle": "did_you_know",
     "visual_keywords": ["club", "night", "neon", "dance"]},
]

TREND_PROMPT = """Today is {today}. Grand Theft Auto VI was released on November 19, 2026.
Use Google Search to find what GTA 6 players are talking about RIGHT NOW (last ~72 hours):
Reddit r/GTA6, YouTube, X, gaming news. Good topics: discoveries, easter eggs, hidden locations,
useful tips, money methods in story mode, vehicles, police/wanted behaviour, wildlife, GTA 5 vs GTA 6 changes,
patches and official Rockstar news.

EXCLUDE: story spoilers (endings, character deaths, plot twists), leaks, rumours, GTA Online cheats/exploits,
anything you could not confirm in at least one source, and anything that is NOT in-game gameplay:
real-world news, sales/records, studio or business news, real people's reactions, crime statistics, memes.

The Short will be illustrated with GENERIC gameplay clips of one category (driving, police, combat, water,
city streets) - NOT with footage of a specific location, menu, code or mission. Rate each topic with
"visual_fit" 1-5: 5 = any clip of that category shows it well (e.g. police chase behaviour),
1 = needs a specific spot/menu/screen we do not have (e.g. a keypad code, a patch notes list).

Return 6-10 topics as JSON inside a ```json code block, exactly this shape:
{{"topics": [{{
  "topic": "short topic name",
  "facts": ["1-3 short verified facts a script may state"],
  "hook_fact": "the single most surprising concrete fact, max 15 words",
  "angle": "one of: {angles}",
  "category": "one of: cars, police, water, heist, city (which gameplay footage fits best)",
  "visual_keywords": ["3-6 words describing footage that would show it"],
  "visual_fit": 4,
  "hours_old": 24
}}]}}"""


# ----------------------------------------------------------------------------- helpers

def _norm_words(text: str) -> set[str]:
    stop = {"gta", "6", "the", "a", "in", "of", "to", "and", "your", "you", "is", "are", "this", "for", "vi",
            "vice", "city", "how", "what", "with", "on", "from", "most", "players"}
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in stop and len(w) > 2}


def topic_key(topic: dict[str, Any]) -> str:
    words = sorted(_norm_words(topic.get("topic", "")))[:6]
    return "-".join(words) or "topic"


def _similar(a: str, b: str) -> bool:
    wa, wb = _norm_words(a), _norm_words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.5


def _extract_json(text: str) -> dict[str, Any] | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    raw = m.group(1) if m else None
    if raw is None:
        s, e = (text or "").find("{"), (text or "").rfind("}")
        raw = text[s:e + 1] if s >= 0 and e > s else None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _clean_topic(t: dict[str, Any], sources: list[str]) -> dict[str, Any] | None:
    name = str(t.get("topic", "")).strip()
    cat = str(t.get("category", "")).strip().lower()
    angle = str(t.get("angle", "")).strip().lower()
    if not name or cat not in VALID_CATEGORIES:
        return None
    if angle not in ANGLES:
        angle = "news"
    facts = [str(f).strip() for f in (t.get("facts") or []) if str(f).strip()][:3]
    kws = [str(k).strip().lower() for k in (t.get("visual_keywords") or []) if str(k).strip()][:6]
    try:
        hours = float(t.get("hours_old", 48))
    except Exception:
        hours = 48.0
    try:
        fit = int(float(t.get("visual_fit", 0)))
    except Exception:
        fit = 0
    if fit < 3:
        return None  # our generic footage could not show it -> voiceover would not match the picture
    return {
        "topic": name[:90],
        "facts": facts,
        "hook_fact": str(t.get("hook_fact", "")).strip()[:120],
        "angle": angle,
        "category": cat,
        "visual_keywords": kws,
        "hours_old": hours,
        "visual_fit": fit,
        "sources": sources[:5],
        "source": "trend",
    }


# ----------------------------------------------------------------------------- live trends

def fetch_trends(client, models: list[str] | None = None) -> list[dict[str, Any]]:
    """One grounded Gemini request. Returns [] on any failure (the pool is the fallback)."""
    from google.genai import types
    try:
        from video_narrator import UTILITY_MODELS, is_billing_exhausted, is_model_unavailable_for_key
    except Exception:
        UTILITY_MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash"]
        is_model_unavailable_for_key = lambda e: "404" in e or "403" in e
        is_billing_exhausted = lambda e: "402" in e and "resource_exhausted" in e.lower()
    prompt = TREND_PROMPT.format(today=datetime.now(timezone.utc).strftime("%B %d, %Y"),
                                 angles=", ".join(ANGLES))
    unverified: list[dict[str, Any]] = []
    for model in (models or UTILITY_MODELS):
        print(f"   [Trends] hledam trendy pres {model} (Google Search, muze trvat 1-5 min)...", flush=True)
        try:
            res = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.4,
                    http_options=types.HttpOptions(timeout=300000),
                ),
            )
            data = _extract_json(getattr(res, "text", "") or "")
            if not data:
                raise ValueError("no JSON in grounded answer")
            sources: list[str] = []
            try:
                gm = res.candidates[0].grounding_metadata
                for ch in (gm.grounding_chunks or []):
                    uri = getattr(getattr(ch, "web", None), "uri", None)
                    if uri:
                        sources.append(uri)
            except Exception:
                pass
            topics = [ct for ct in (_clean_topic(t, sources) for t in data.get("topics", [])) if ct]
            if topics and sources:
                print(f"   [Trends] {len(topics)} trendu pres {model} ({len(sources)} zdroju).")
                return topics
            if topics and not unverified:
                # No web sources = the model may not have searched at all. Keep as a last resort only:
                # no facts, and weighted like an evergreen topic, not a trend.
                for ct in topics:
                    ct["facts"], ct["hook_fact"], ct["source"] = [], "", "unverified"
                unverified = topics
            print(f"   [Trends] {model}: odpoved bez zdroju z webu, zkousim dalsi model.")
        except Exception as e:
            msg = str(e)
            if is_billing_exhausted(msg):
                print("   [Trends] Gemini kredit vycerpan (402) - trendy preskakuji.")
                break
            if is_model_unavailable_for_key(msg):
                continue
            print(f"   [Trends] {model} selhal: {msg[:140]}")
    if unverified:
        print(f"   [Trends] zadny model nevratil zdroje - pouzivam {len(unverified)} neoverenych temat bez faktu.")
    return unverified


def load_trends(client=None, force: bool = False) -> list[dict[str, Any]]:
    cached: dict[str, Any] = {}
    if TRENDS_FILE.exists():
        try:
            cached = json.loads(TRENDS_FILE.read_text(encoding="utf-8"))
        except Exception:
            cached = {}
    fresh = time.time() - float(cached.get("fetched_at", 0)) < TRENDS_TTL_SEC
    if cached.get("topics") and fresh and not force:
        return cached["topics"]
    if client is None:
        return cached.get("topics", [])
    topics = fetch_trends(client)
    if topics:
        TRENDS_FILE.write_text(json.dumps({"fetched_at": int(time.time()), "topics": topics}, indent=2,
                                          ensure_ascii=False), encoding="utf-8")
        return topics
    return cached.get("topics", []) if fresh else []


# ----------------------------------------------------------------------------- choosing

def _recent_usage(history: list[dict] | None, hours: float) -> tuple[list[str], list[str]]:
    cutoff = time.time() - hours * 3600
    topics, titles = [], []
    for e in history or []:
        if not isinstance(e, dict) or float(e.get("time", 0)) < cutoff:
            continue
        if e.get("topic"):
            topics.append(str(e["topic"]))
        if e.get("title"):
            titles.append(str(e["title"]))
    return topics, titles


def choose_topic(
    history: list[dict] | None,
    clip_counts: dict[str, int],
    trends: list[dict[str, Any]] | None = None,
    learning: dict[str, Any] | None = None,
    min_clips: int = 8,
    rng: random.Random | None = None,
) -> dict[str, Any] | None:
    """Weighted pick: fresh trends > evergreen pool, x learned category/angle weights, no recent repeats."""
    rng = rng or random.Random()
    learning = learning or {}
    cat_w = learning.get("category_weights", {})
    ang_w = learning.get("angle_weights", {})
    recent_topics_72, recent_titles_72 = _recent_usage(history, 72)
    recent_topics_7d, _ = _recent_usage(history, 24 * 7)
    last_cat = next((e.get("category") for e in reversed(history or []) if isinstance(e, dict) and e.get("category")), None)

    def blocked(t: dict[str, Any], window_topics: list[str]) -> bool:
        name = t.get("topic", "")
        return any(_similar(name, u) for u in window_topics) or any(_similar(name, u) for u in recent_titles_72)

    cands: list[tuple[float, dict[str, Any]]] = []
    for t in trends or []:
        if clip_counts.get(t["category"], 0) < min_clips or blocked(t, recent_topics_72):
            continue
        fit = int(t.get("visual_fit", 0) or 0)
        if fit < 3:
            continue  # cached trends from before the visual_fit filter, or topics our clips can't show
        if t.get("source") == "unverified":
            base = 1.0  # no web sources -> same weight as an evergreen topic
        else:
            base = 6.0 if float(t.get("hours_old", 48)) <= 48 else 4.0  # trends win ~2/3 of picks with 6-10 trends
        base *= fit / 5.0
        cands.append((base, t))
    for t in TOPIC_POOL:
        if clip_counts.get(t["category"], 0) < min_clips or blocked(t, recent_topics_7d):
            continue
        cands.append((1.0, {**t, "facts": [], "hook_fact": "", "sources": [], "source": "pool"}))
    if not cands:
        return None

    weighted = []
    for base, t in cands:
        w = base * float(cat_w.get(t["category"], 1.0)) * float(ang_w.get(t["angle"], 1.0))
        if t["category"] == last_cat:
            w *= 0.5  # variety: avoid the same pillar twice in a row
        weighted.append((max(w, 0.01), t))
    total = sum(w for w, _ in weighted)
    r = rng.uniform(0, total)
    acc = 0.0
    for w, t in weighted:
        acc += w
        if acc >= r:
            out = dict(t)
            out["key"] = topic_key(out)
            return out
    out = dict(weighted[-1][1])
    out["key"] = topic_key(out)
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="stahnout trendy ted (ignoruje 12h cache)")
    a = ap.parse_args()
    from video_narrator import _load_api_key
    from google import genai
    cl = genai.Client(api_key=_load_api_key())
    for t in load_trends(cl, force=a.refresh):
        print(f"- [{t['category']}/{t['angle']}] {t['topic']}  | {t.get('hook_fact', '')}")
