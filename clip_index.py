#!/usr/bin/env python3
"""
clip_index.py - a searchable description of every B-roll clip, so the bot can pick footage that
actually shows what the script talks about (instead of 5 coarse categories from the filename).

downloads/broll/clip_index.json:
  { "cars_xyz_123.mp4": {"category": "cars", "desc": "red convertible drifting on causeway at sunset",
                         "keywords": ["convertible", "drift", "causeway", "sunset"], "tagged_at": 1796...},
    "city_old_007.mp4": {"category": "skip", ...}    # cutscene/menu -> never used
  }

Index the existing library (cheap: ~20 frames per Gemini request, cheapest model first):
  venv/bin/python3 -u clip_index.py              # only clips without an entry
  venv/bin/python3 -u clip_index.py --all        # re-tag everything (fixes the old "everything is city" library)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
BROLL_DIR = BASE_DIR / "downloads" / "broll"
TEMP_DIR = BASE_DIR / "temp"
INDEX_NAME = "clip_index.json"
CATEGORIES = ["water", "police", "cars", "heist", "city"]

# Frame tagging: Hydrogen first (project rule: Carbon only writes scripts, everything else Hydrogen).
TAG_MODELS = ["gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]

TAG_PROMPT = """You get {n} GTA 6 frames, numbered 0..{last}. For EACH frame return:
- "category": exactly one of
   'cutscene' (cinematic story scene: letterbox bars, no HUD/minimap, dialogue close-up, scripted camera;
               also pause menus, map/phone/loading screens, black or blurry frames),
   'water' (ocean, boats, swamps, beach, jet skis), 'police' (cop cars, sirens, helicopters, pursuits),
   'cars' (driving, drifting, customization, motorbikes), 'heist' (gunfights, weapons, robberies, explosions),
   'city' (streets, pedestrians, buildings, clubs, malls, interiors)
- "desc": what is visibly happening, max 12 words, concrete (vehicle type/colour, place, action, time of day)
- "keywords": 3-6 lowercase single words for searching (objects, actions, places)

Return ONLY valid JSON: {{"results": [{{"i": 0, "category": "...", "desc": "...", "keywords": ["..."]}}, ...]}}
with exactly {n} entries."""


class TagStats:
    requests = 0


# ----------------------------------------------------------------------------- index io

def index_path(broll_dir: str | Path = BROLL_DIR) -> Path:
    return Path(broll_dir) / INDEX_NAME


def load_index(broll_dir: str | Path = BROLL_DIR) -> dict[str, dict[str, Any]]:
    p = index_path(broll_dir)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_index(index: dict[str, dict[str, Any]], broll_dir: str | Path = BROLL_DIR) -> None:
    p = index_path(broll_dir)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def update_index(entries: dict[str, dict[str, Any]], broll_dir: str | Path = BROLL_DIR) -> None:
    idx = load_index(broll_dir)
    idx.update(entries)
    save_index(idx, broll_dir)


# ----------------------------------------------------------------------------- relevance

_STEM = re.compile(r"(ing|ers|er|es|s)$")


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(w) < 3:
            continue
        out.add(w)
        out.add(_STEM.sub("", w) or w)
    return out


def relevance(clip: dict[str, Any], keywords: list[str] | None) -> int:
    """How many topic keywords the clip's description/keywords/filename mention."""
    if not keywords:
        return 0
    hay = _words(" ".join([clip.get("desc", ""), " ".join(clip.get("keywords", []) or []),
                           clip.get("clip_name", "").replace("_", " ")]))
    score = 0
    for kw in keywords:
        kw_words = _words(kw)
        if kw_words and kw_words & hay:
            score += 1
    return score


# ----------------------------------------------------------------------------- tagging

def tag_frames(client, frames: list[Path], models: list[str] | None = None) -> list[dict[str, Any]] | None:
    """One Gemini request for up to ~20 frames. Returns one dict per frame (category may be 'skip')
    or None when no model answered."""
    from google.genai import types
    try:
        from video_narrator import is_billing_exhausted, is_model_unavailable_for_key
    except Exception:
        is_model_unavailable_for_key = lambda e: ("404" in e or "403" in e or "limit: 0" in e.lower())
        is_billing_exhausted = lambda e: "402" in e and "resource_exhausted" in e.lower()

    contents: list[Any] = [TAG_PROMPT.format(n=len(frames), last=len(frames) - 1)]
    for idx, fp in enumerate(frames):
        contents.append(f"Frame {idx}:")
        contents.append(types.Part.from_bytes(data=Path(fp).read_bytes(), mime_type="image/jpeg"))

    for model_name in (models or TAG_MODELS):
        for attempt in (1, 2):
            try:
                TagStats.requests += 1
                res = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                        http_options=types.HttpOptions(timeout=90000),
                    ),
                )
                data = json.loads((res.text or "").strip())
                items = data.get("results", data) if isinstance(data, dict) else data
                out: list[dict[str, Any]] = [{"category": "skip", "desc": "", "keywords": []} for _ in frames]
                got = 0
                for it in items:
                    i = int(it.get("i", -1))
                    if not 0 <= i < len(frames):
                        continue
                    cat = str(it.get("category", "")).lower().strip()
                    kws = [re.sub(r"[^a-z0-9 ]", "", str(k).lower()).strip()
                           for k in (it.get("keywords") or [])][:6]
                    out[i] = {
                        "category": "skip" if cat == "cutscene" else (cat if cat in CATEGORIES else "skip"),
                        "desc": str(it.get("desc", "")).strip()[:100],
                        "keywords": [k for k in kws if k],
                    }
                    got += 1
                if got < max(1, int(len(frames) * 0.8)):
                    raise ValueError(f"model vratil jen {got}/{len(frames)} vysledku")
                print(f"    🧠 {len(frames)} snimku otagovano 1 requestem ({model_name})")
                return out
            except Exception as e:
                msg = str(e)
                if is_billing_exhausted(msg):
                    print("    ⛔ Gemini kredit vycerpan (402) - tagovani konci.")
                    return None
                if is_model_unavailable_for_key(msg):
                    print(f"    -> {model_name} neni pro klic dostupny, zkousim dalsi.")
                    break
                print(f"    ⚠️ {model_name} pokus {attempt}: {msg[:140]}")
                time.sleep(3 * attempt)
    return None


def _frame(ffmpeg: str, clip: Path, out: Path) -> bool:
    res = subprocess.run([ffmpeg, "-y", "-nostdin", "-ss", "2.0", "-i", str(clip), "-frames:v", "1",
                          "-vf", "scale=360:-2", "-q:v", "4", str(out)], capture_output=True, timeout=60)
    return res.returncode == 0 and out.exists() and out.stat().st_size > 1500


def index_library(client, broll_dir: Path = BROLL_DIR, retag_all: bool = False, batch: int = 20,
                  limit: int = 0) -> dict[str, int]:
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    idx = load_index(broll_dir)
    clips = sorted(p for p in Path(broll_dir).glob("*.mp4") if p.stat().st_size > 50_000)
    todo = [c for c in clips if retag_all or c.name not in idx]
    if limit:
        todo = todo[:limit]
    print(f"Klipu v knihovne: {len(clips)} | k otagovani: {len(todo)} | ~{(len(todo) + batch - 1) // batch} requestu")
    work = TEMP_DIR / f"index_{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    stats = {"tagged": 0, "skip": 0, "changed_category": 0}
    try:
        for start in range(0, len(todo), batch):
            chunk = todo[start:start + batch]
            frames, ok_clips = [], []
            for c in chunk:
                f = work / (c.stem + ".jpg")
                if _frame(ffmpeg, c, f):
                    frames.append(f)
                    ok_clips.append(c)
            if not frames:
                continue
            infos = tag_frames(client, frames)
            if infos is None:
                print("❌ Zadny Gemini model neodpovedel - koncim (index zustava ulozeny).")
                break
            entries = {}
            for c, info in zip(ok_clips, infos):
                old_prefix = c.name.split("_", 1)[0]
                if info["category"] == "skip":
                    stats["skip"] += 1
                elif old_prefix in CATEGORIES and old_prefix != info["category"]:
                    stats["changed_category"] += 1
                entries[c.name] = {**info, "tagged_at": int(time.time())}
                stats["tagged"] += 1
            update_index(entries, broll_dir)
            print(f"  [{min(start + batch, len(todo))}/{len(todo)}] ulozeno do {INDEX_NAME}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"Hotovo: otagovano {stats['tagged']}, cutscena/menu (nepouzije se) {stats['skip']}, "
          f"jina kategorie nez v nazvu souboru {stats['changed_category']} | Gemini requestu: {TagStats.requests}")
    return stats


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Popis a kategorizace B-roll klipu (davkove, levne)")
    ap.add_argument("--all", action="store_true", help="pretagovat vsechny klipy, i ty uz v indexu")
    ap.add_argument("--batch", type=int, default=20)
    ap.add_argument("--limit", type=int, default=0, help="jen prvnich N klipu (test)")
    a = ap.parse_args()
    from harvest_gameplay_ai import load_gemini_client
    cl = load_gemini_client()
    if cl:
        index_library(cl, retag_all=a.all, batch=max(1, min(a.batch, 40)), limit=a.limit)
