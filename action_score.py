"""
Free, local "where is the action" scoring for the harvester (ffmpeg only, no AI, no money).

For a downloaded gameplay video it measures, in 0.5 s bins:
  - motion:  ffmpeg scene score between frames 0.5 s apart (camera/vehicle movement, chaos on screen)
  - cuts:    spikes of the same score (hard cut, loading screen, menu) -> a clip must not span one
  - audio:   RMS loudness and transients (peak - RMS: gunshots, crashes, impacts) from the audio track
and turns them into a score per candidate window. `pick_windows` then takes the best windows with a minimum gap,
so one long chase does not fill the library with near-identical shots.

Near-duplicates: `dhash` (64-bit difference hash of a frame) against every clip already in the library
(cache: downloads/broll/dhash.json).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"
BIN = 0.5                 # seconds per bin
CUT_SCENE = 0.25          # scene score above this = hard cut (cutscene shot change, menu, loading screen)
CUT_MARGIN = 8.0          # gameplay = continuous camera: no cut within the window and 8 s around it
DUP_DISTANCE = 10         # dHash Hamming distance <= this = the same shot
MIN_RANGE = 40            # 9x8 thumbnail brighter-darker range below this = flat frame, no reliable hash
# Dec 3 test (PressStartPlay part 1): audio transients ranked cutscene DIALOGUE highest (speech has a high crest
# factor), so they are only reported, not scored; loudness keeps a small weight (engines, shots, crashes).
W_MOTION, W_LOUD = 0.85, 0.15


def _run(cmd: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def motion_series(video: str) -> list[float]:
    """Scene-change score per 0.5 s bin (frame t vs t - 0.5 s)."""
    res = _run([FFMPEG_BIN, "-nostdin", "-threads", "0", "-i", video, "-an",
                "-vf", f"fps={1 / BIN:g},scale=160:-2,select='gte(scene,0)',metadata=print:key=lavfi.scene_score",
                "-f", "null", "-"])
    vals = [float(x) for x in re.findall(r"lavfi\.scene_score=([\d.]+)", res.stderr or "")]
    return vals


def audio_series(audio: str) -> list[tuple[float, float]]:
    """(RMS dB, peak dB) per 0.5 s bin."""
    res = _run([FFMPEG_BIN, "-nostdin", "-i", audio, "-vn",
                "-af", f"aresample=16000,asetnsamples={int(16000 * BIN)},astats=metadata=1:reset=1,"
                       "ametadata=print",  # ffmpeg 4.4 takes only one key= -> print all, parse two
                "-f", "null", "-"])
    rms = re.findall(r"lavfi\.astats\.Overall\.RMS_level=(-?[\d.]+|-inf)", res.stderr or "")
    peak = re.findall(r"lavfi\.astats\.Overall\.Peak_level=(-?[\d.]+|-inf)", res.stderr or "")
    to_f = lambda x: -90.0 if x == "-inf" else max(-90.0, float(x))  # noqa: E731
    return [(to_f(r), to_f(p)) for r, p in zip(rms, peak)]


def _pct_rank(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    n = max(1, len(values) - 1)
    for r, i in enumerate(order):
        ranks[i] = r / n
    return ranks


def window_scores(motion: list[float], audio: list[tuple[float, float]] | None, start: float, end: float,
                  clip_dur: float = 4.5, step: float = 1.0) -> list[dict[str, Any]]:
    """Score every window [t, t + clip_dur) with t in [start, end - clip_dur], every `step` seconds."""
    nb = int(round(clip_dur / BIN))
    if len(motion) < nb + 2:
        return []
    audio = audio or []
    # transient per bin: peak above RMS (crest) + jump of loudness against the previous bin
    trans = []
    for k, (r, p) in enumerate(audio):
        prev = audio[k - 1][0] if k else r
        trans.append(max(0.0, p - r - 6.0) + max(0.0, r - prev - 3.0))
    loud = [r for r, _ in audio]
    wins = []
    t = max(0.0, start)
    while t + clip_dur <= end:
        b0 = int(t / BIN)
        b1 = b0 + nb
        if b1 + 1 > len(motion):
            break
        seg = motion[b0 + 1:b1]           # differences inside the window (first bin compares with before it)
        m0 = max(0, b0 - int(CUT_MARGIN / BIN))
        around = motion[m0:min(len(motion), b1 + int(CUT_MARGIN / BIN))]
        has_cut = any(v > CUT_SCENE for v in around)
        m_sorted = sorted(seg)
        m_med = m_sorted[len(m_sorted) // 2] if m_sorted else 0.0
        a_tr = sum(trans[b0:b1]) / nb if len(trans) >= b1 else 0.0
        a_ld = sum(loud[b0:b1]) / nb if len(loud) >= b1 else -90.0
        wins.append({"t": round(t, 2), "motion": m_med, "trans": a_tr, "loud": a_ld, "cut": has_cut})
        t += step
    if not wins:
        return []
    m_r = _pct_rank([w["motion"] for w in wins])
    has_audio = bool(audio) and any(w["loud"] > -80 for w in wins)
    t_r = _pct_rank([w["trans"] for w in wins]) if has_audio else [0.0] * len(wins)
    l_r = _pct_rank([w["loud"] for w in wins]) if has_audio else [0.0] * len(wins)
    for w, m, tr, ld in zip(wins, m_r, t_r, l_r):
        w["static"] = m < 0.2  # bottom 20 % of motion: standing still, menus, slow walking
        if has_audio:
            w["score"] = round(W_MOTION * m + W_LOUD * ld, 3)
        else:
            w["score"] = round(m, 3)
    return wins


def pick_windows(wins: list[dict[str, Any]], n: int, min_gap: float) -> list[dict[str, Any]]:
    """Greedy: best score first, no cut, not static, at least `min_gap` s from every picked window."""
    picked: list[dict[str, Any]] = []
    for w in sorted((w for w in wins if not w["cut"] and not w["static"]), key=lambda w: -w["score"]):
        if all(abs(w["t"] - p["t"]) >= min_gap for p in picked):
            picked.append(w)
            if len(picked) >= n:
                break
    return sorted(picked, key=lambda w: w["t"])


# ----------------------------------------------------------------------------- near-duplicate detection

def dhash(src: str, at: float) -> int | None:
    """64-bit difference hash of the frame at `at` s (9x8 grayscale, compare horizontal neighbours)."""
    res = subprocess.run([FFMPEG_BIN, "-nostdin", "-v", "error", "-ss", f"{at:.2f}", "-i", src, "-frames:v", "1",
                          "-vf", "scale=9:8:flags=area,format=gray", "-f", "rawvideo", "-"],
                         capture_output=True, timeout=60)
    px = res.stdout
    if res.returncode != 0 or len(px) < 72:
        return None
    if max(px[:72]) - min(px[:72]) < MIN_RANGE:
        return None  # flat frame (night, sky, fade): the hash says nothing, it matched unrelated clips
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def library_hashes(broll_dir: str | Path) -> dict[str, list[int]]:
    """{clip_name: [hash at 0.8 s, hash at 3.2 s]} for every library clip; cached in dhash.json."""
    broll_dir = Path(broll_dir)
    cache_path = broll_dir / "dhash.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    names = sorted(p.name for p in broll_dir.glob("*.mp4"))
    changed = False
    for name in names:
        if name not in cache:
            hs = [dhash(str(broll_dir / name), at) for at in (0.8, 3.2)]
            cache[name] = [h for h in hs if h is not None]
            changed = True
    for gone in set(cache) - set(names):
        cache.pop(gone)
        changed = True
    if changed:
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
    return cache


def is_duplicate(hashes: list[int], known: list[list[int]]) -> bool:
    """Same shot = BOTH frames (0.8 s and 3.2 s) match the same library clip. One matching frame gave false
    positives between unrelated dark clips; clips with a flat frame (only one hash) are never called duplicates."""
    if len(hashes) != 2:
        return False
    return any(len(k) == 2 and hamming(hashes[0], k[0]) <= DUP_DISTANCE and hamming(hashes[1], k[1]) <= DUP_DISTANCE
               for k in known)


def add_hashes(broll_dir: str | Path, entries: dict[str, list[int]]) -> None:
    cache_path = Path(broll_dir) / "dhash.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    cache.update(entries)
    cache_path.write_text(json.dumps(cache), encoding="utf-8")


if __name__ == "__main__":  # quick check: venv/bin/python3 action_score.py VIDEO [AUDIO]
    import sys
    v = sys.argv[1]
    a = sys.argv[2] if len(sys.argv) > 2 else None
    m = motion_series(v)
    au = audio_series(a) if a else None
    ws = window_scores(m, au, 0, len(m) * BIN)
    best = pick_windows(ws, 10, 20)
    print(f"{len(m)} binu, {len(ws)} oken, {sum(w['cut'] for w in ws)} se strihem, {sum(w['static'] for w in ws)} statickych")
    for w in best:
        print(w)
