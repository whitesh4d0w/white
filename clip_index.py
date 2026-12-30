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

# Frame tagging: Flash-Lite first (cheapest, $0.30/$2.50 per 1M; budget 300 CZK/month), Hydrogen as fallback.
TAG_MODELS = ["gemini-3.5-flash-lite", "gemini-4-hydrogen"]

TAG_PROMPT = """You get {n} GTA 6 images, numbered 0..{last}. An image is one clip: either one frame or two frames of
the same clip side by side (judge both halves together). For EACH image return:
- "category": exactly one of
   'cutscene' (cinematic story scene: letterbox bars, no HUD/minimap, dialogue close-up, scripted camera;
               also pause menus, map/phone/loading screens, black or blurry frames),
   'water' (ocean, boats, swamps, beach, jet skis), 'police' (cop cars, sirens, helicopters, pursuits),
   'cars' (driving, drifting, customization, motorbikes), 'heist' (gunfights, weapons, robberies, explosions),
   'city' (streets, pedestrians, buildings, clubs, malls, interiors)
- "has_subtitles": true when in-game dialogue subtitles (lines of spoken text, usually white, in the lower part of the
   picture) are visible in ANY frame. HUD, minimap, button prompts, street signs and shop names are NOT subtitles.
- "desc": what is visibly happening, max 12 words, concrete (vehicle type/colour, place, action, time of day)
- "keywords": 3-6 lowercase single words for searching (objects, actions, places)

Return ONLY valid JSON: {{"results": [{{"i": 0, "category": "...", "has_subtitles": false, "desc": "...", "keywords": ["..."]}}, ...]}}
with exactly {n} entries."""

# Dark / blurry thresholds (calibrated Dec 2026 on 452 clips: luma < 30 = night scene you can barely read,
# sharp < 150 = smoke, underwater haze, motion blur). Such clips must never end a Short or carry the CTA.
DARK_LUMA = 30.0
BLURRY_SHARP = 150.0
_Q_W, _Q_H = 144, 256


def measure_quality(path: str | Path) -> dict[str, float] | None:
    """Mean brightness (0-255) and sharpness (variance of the Laplacian) of 4 frames (1 fps). Local, free."""
    import numpy as np
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    try:
        raw = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-vf",
                              f"fps=1,scale={_Q_W}:{_Q_H},format=gray", "-frames:v", "4", "-f", "rawvideo", "-"],
                             capture_output=True, timeout=60).stdout
    except Exception:
        return None
    n = len(raw) // (_Q_W * _Q_H)
    if n == 0:
        return None
    f = np.frombuffer(raw[:n * _Q_W * _Q_H], np.uint8).reshape(n, _Q_H, _Q_W).astype(np.float32)
    lap = -4 * f[:, 1:-1, 1:-1] + f[:, :-2, 1:-1] + f[:, 2:, 1:-1] + f[:, 1:-1, :-2] + f[:, 1:-1, 2:]
    return {"luma": round(float(f.mean()), 1), "sharp": round(float(np.median(lap.reshape(n, -1).var(axis=1))), 1)}


# Burned-in dialogue subtitles: cropped away at render time instead of dropping the clip. Measured per clip
# (sub_crop = fraction cut from the bottom, the frame is then zoomed back to 1080x1920 from the top centre).
# Dec 2026, 200 clips: subtitle top edge median 0.886 of the height, 5th pct 0.833 -> a fixed 10 % crop left
# half-cut text; per-clip crop + 2 % margin, max 22 % (beyond that the zoom hurts -> clip stays unused).
MAX_SUB_CROP = 0.22
SUB_CROP_MARGIN = 0.02


def subtitle_top(path: str | Path) -> float | None:
    """Highest top edge (0..1 of the height) of white subtitle-like text in the lower part of 9 frames."""
    import numpy as np
    w, h = 360, 640
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    try:
        raw = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-vf",
                              f"fps=2,scale={w}:{h},format=gray", "-frames:v", "9", "-f", "rawvideo", "-"],
                             capture_output=True, timeout=60).stdout
    except Exception:
        return None
    n = len(raw) // (w * h)
    if n == 0:
        return None
    frames = np.frombuffer(raw[:n * w * h], np.uint8).reshape(n, h, w).astype(np.int16)
    y0, y1 = int(h * 0.62), int(h * 0.985)
    tops = []
    for fr in frames:
        reg = fr[y0:y1]
        # white glyph pixels next to a sharp horizontal edge (text strokes), counted per row
        edge = (reg[:, 1:] > 190) & (np.abs(np.diff(reg, axis=1)) > 70)
        rows = np.where(edge.sum(axis=1) >= 10)[0]
        for r in rows:
            if ((rows >= r) & (rows <= r + 6)).sum() >= 4:  # a band of text, not one bright line
                tops.append((y0 + int(r)) / h)
                break
    return min(tops) if tops else None


def trim_black_bars(path: str | Path, max_px: int = 200) -> int:
    """Cut thin black rows off the top/bottom of a finished 1080x1920 clip and zoom it back (in place, local).
    A row counts as bar only when its brightest pixel stays dark for the whole clip. Returns the rows removed.
    Dec 30, 2026: one CC BY source had a 28 px bar under the picture, too thin for the letterbox filter."""
    import numpy as np
    path = Path(path)
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "fps=2,scale=270:1920,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True)
    if r.returncode != 0 or len(r.stdout) < 1920 * 270:
        return 0
    a = np.frombuffer(r.stdout, np.uint8)
    f = a[:len(a) // (1920 * 270) * 1920 * 270].reshape(-1, 1920, 270)
    # A bar is one flat black; the dark sky or road of a night scene also stays under 32 but has texture.
    hi, lo = f.max(axis=(0, 2)).astype(int), f.min(axis=(0, 2)).astype(int)
    flat = (hi < 32) & (hi - lo <= 6)
    top = bot = 0
    while top < max_px and flat[top]:
        top += 1
    while bot < max_px and flat[1919 - bot]:
        bot += 1
    top, bot = (top if top > 3 else 0), (bot if bot > 3 else 0)
    if not (top or bot) or top >= max_px or bot >= max_px:  # nothing, or a dark scene rather than a bar
        return 0
    h = (1920 - top - bot - 2) // 2 * 2
    w = int(h * 9 / 16) // 2 * 2
    tmp = path.with_name("tmp_" + path.name)
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vf",
                        f"crop={w}:{h}:{(1080 - w) // 2}:{top},scale=1080:1920:flags=lanczos,setsar=1",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(tmp)],
                       capture_output=True)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 50000:
        tmp.unlink(missing_ok=True)
        return 0
    os.replace(tmp, path)
    return top + bot


def subtitle_crop_for(path: str | Path) -> float | None:
    """Bottom crop that removes the subtitles, or None when they cannot be found / sit too high."""
    top = subtitle_top(path)
    if top is None:
        return None
    crop = round(1.0 - top + SUB_CROP_MARGIN + 0.005, 3)
    return crop if crop <= MAX_SUB_CROP else None


def usable(info: dict[str, Any]) -> bool:
    """Clip may be used: not skip, and subtitles (if any) can be cropped away."""
    if not info or info.get("category") == "skip":
        return False
    return not info.get("has_subtitles") or bool(info.get("sub_crop"))


def fill_sub_crop(broll_dir: str | Path = BROLL_DIR, force: bool = False, workers: int = 6) -> dict[str, int]:
    """Measure sub_crop for clips flagged has_subtitles (local, free)."""
    from concurrent.futures import ThreadPoolExecutor
    idx = load_index(broll_dir)
    todo = [k for k, v in idx.items() if v.get("has_subtitles") and (force or "sub_crop" not in v)
            and (Path(broll_dir) / k).exists()]
    if not todo:
        return {"measured": 0, "croppable": 0}
    with ThreadPoolExecutor(workers) as ex:
        res = list(ex.map(lambda k: subtitle_crop_for(Path(broll_dir) / k), todo))
    entries = {k: {**idx[k], "sub_crop": c} for k, c in zip(todo, res)}
    update_index(entries, broll_dir)
    return {"measured": len(todo), "croppable": sum(1 for c in res if c)}


def is_low_quality(info: dict[str, Any]) -> bool:
    """True for dark or blurry clips (unknown quality counts as fine)."""
    luma, sharp = info.get("luma"), info.get("sharp")
    return (luma is not None and float(luma) < DARK_LUMA) or (sharp is not None and float(sharp) < BLURRY_SHARP)


def quality_score(info: dict[str, Any]) -> float:
    """0..1, higher = brighter and sharper (used to pick the clip under the CTA)."""
    luma = float(info.get("luma") if info.get("luma") is not None else 60.0)
    sharp = float(info.get("sharp") if info.get("sharp") is not None else 500.0)
    return 0.5 * min(luma / 90.0, 1.0) + 0.5 * min(sharp / 1000.0, 1.0)


def fill_quality(broll_dir: str | Path = BROLL_DIR, names: list[str] | None = None, workers: int = 6) -> int:
    """Measure clips that have no luma/sharp in the index yet (all, or just `names`). Returns how many."""
    from concurrent.futures import ThreadPoolExecutor
    idx = load_index(broll_dir)
    pool = names if names is not None else [p.name for p in Path(broll_dir).glob("*.mp4")]
    todo = [n for n in pool if "luma" not in idx.get(n, {}) and (Path(broll_dir) / n).exists()]
    if not todo:
        return 0
    with ThreadPoolExecutor(workers) as ex:
        res = list(ex.map(lambda n: measure_quality(Path(broll_dir) / n), todo))
    entries = {}
    for n, q in zip(todo, res):
        if q:
            entries[n] = {**idx.get(n, {}), **q}
    if entries:
        update_index(entries, broll_dir)
    return len(entries)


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
                out: list[dict[str, Any]] = [{"category": "skip", "has_subtitles": False, "desc": "", "keywords": []}
                                             for _ in frames]
                got = 0
                for it in items:
                    i = int(it.get("i", -1))
                    if not 0 <= i < len(frames):
                        continue
                    cat = str(it.get("category", "")).lower().strip()
                    kws = [re.sub(r"[^a-z0-9 ]", "", str(k).lower()).strip()
                           for k in (it.get("keywords") or [])][:6]
                    subs = it.get("has_subtitles") is True or str(it.get("has_subtitles", "")).lower() == "true"
                    out[i] = {
                        # dialogue subtitles keep the real category: the renderer crops them away (sub_crop),
                        # clips whose subtitles sit too high stay unused (see usable())
                        "category": "skip" if cat == "cutscene" else (cat if cat in CATEGORIES else "skip"),
                        "has_subtitles": bool(subs),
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
    """Two frames (0.8 s and 3.2 s) side by side: dialogue subtitles are often visible only part of the clip."""
    res = subprocess.run([ffmpeg, "-y", "-nostdin", "-ss", "0.8", "-i", str(clip), "-ss", "3.2", "-i", str(clip),
                          "-filter_complex", "[0:v]scale=320:-2[a];[1:v]scale=320:-2[b];[a][b]hstack=inputs=2",
                          "-frames:v", "1", "-q:v", "4", str(out)], capture_output=True, timeout=60)
    if res.returncode != 0 or not out.exists() or out.stat().st_size <= 1500:
        # very short clip: fall back to one frame
        res = subprocess.run([ffmpeg, "-y", "-nostdin", "-ss", "1.0", "-i", str(clip), "-frames:v", "1",
                              "-vf", "scale=320:-2", "-q:v", "4", str(out)], capture_output=True, timeout=60)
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
    n_q = fill_quality(broll_dir)
    if n_q:
        print(f"Jas/ostrost zmerena u {n_q} klipu (lokalne, zdarma).")
        idx = load_index(broll_dir)
    stats = {"tagged": 0, "skip": 0, "changed_category": 0, "subtitles": 0}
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
                if info.get("has_subtitles"):
                    stats["subtitles"] += 1
                if info["category"] == "skip":
                    stats["skip"] += 1
                elif old_prefix in CATEGORIES and old_prefix != info["category"]:
                    stats["changed_category"] += 1
                prev = idx.get(c.name, {})
                q = {k: prev[k] for k in ("luma", "sharp", "sub_crop") if k in prev}
                entries[c.name] = {**info, **q, "tagged_at": int(time.time())}
                stats["tagged"] += 1
            update_index(entries, broll_dir)
            print(f"  [{min(start + batch, len(todo))}/{len(todo)}] ulozeno do {INDEX_NAME}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    sc = fill_sub_crop(broll_dir)
    if sc["measured"]:
        print(f"Titulky: zmereno {sc['measured']} klipu, orezem zachranitelnych {sc['croppable']}.")
    print(f"Hotovo: otagovano {stats['tagged']}, nepouzije se (cutscena/menu/titulky) {stats['skip']}, "
          f"z toho s titulky dialogu {stats['subtitles']}, "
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
