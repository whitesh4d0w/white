#!/usr/bin/env python3
"""
harvest_moments.py - library of "moments" for the MOMENTS format (owner approved 2026-12-03).

A moment = 8-20 s of gameplay / cutscene WITH the game's own audio, where a character says or does something
that works on its own (funny, savage, surprising reaction). In the Short the narrator sets it up in one
sentence, then the game plays the payoff ("if you refuse to take the bag... -> 'Whatever.'").

Pipeline per source (approved sources only, see downloads/broll/SOURCES.txt):
  1. audio only (yt-dlp, ~60 MB/h)                                    free
  2. Whisper base.en with word timestamps, VAD (cached transcript)    free, local, ~15x realtime
  3. dialogue windows 4-16 s -> cheap text model rates them 1-10      ~1 flash-lite call per 60 windows
  4. best non-overlapping windows: download only that section, 9:16 crop, keep audio, crop burned-in subs
  5. one cheap vision call per 8 moments checks setup vs picture      ~1 call per 8 moments
Index: downloads/moments/moments_index.json

Usage: venv/bin/python3 -u harvest_moments.py --id tvKUBDtWpYo [--max 15] [--until 0.7] [--min-score 7]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
MOMENTS_DIR = BASE_DIR / "downloads" / "moments"
SRC_DIR = BASE_DIR / "downloads" / "moments_src"
INDEX_PATH = MOMENTS_DIR / "moments_index.json"
FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"

# Only sources with a free-to-use statement or the owner's explicit approval (memory: broll-source-policy).
ALLOWED_SOURCES = {
    "cmbyetOax5k": "PressStartPlay part 1 (free to use)",
    "gi5sORTrvjI": "PressStartPlay part 3 (free to use)",
    "5C1f_-y0yUw": "Stoic GTA (free to use)",
    "AMqCO1y_2tM": "PressStartPlay part 5 (free to use)",
    "0I67_6EeLlU": "PressStartPlay part 6 (free to use)",
    "rlluMwJXbqg": "Fox - No Copyright Gameplay #1 (Creative Commons, credit optional)",
    "1ttGc9enBF4": "NoAnnoyingCommentary (owner-approved)",
    "tvKUBDtWpYo": "NoAnnoyingCommentary (owner-approved)",
    "HBs5bWSq66Y": "TheGamingRevolution (owner-approved)",
}
# Creative Commons sources verified and credited through footage_credits.py --add (credit goes to the description).
import footage_credits  # noqa: E402
ALLOWED_SOURCES.update({k: f"{v['channel']} (CC BY)" for k, v in footage_credits.load().items()})
PRE_PAD = 6.0      # seconds of picture before the first line: room for the narrator's setup sentence
POST_PAD = 1.2     # after the last line (reaction face / beat)
WIN_MIN, WIN_MAX = 3.0, 16.0
MAX_GAP = 2.5      # silence between lines that still counts as one exchange
RATE_MODELS = ["gemini-3.5-flash-lite", "gemini-4-hydrogen"]  # cheapest first: a 2 h source = ~5 calls
VIDEO_FORMAT = ("bestvideo[height<=1080][vcodec^=avc1]/bestvideo[height<=1080][dynamic_range=SDR]"
                "/bestvideo[height<=1080]")

# every video alternative needs its own +bestaudio ("a/b/c+bestaudio" only gave the last one audio -> 12 silent moments)
WITH_AUDIO = "/".join(f"{x}+bestaudio" for x in VIDEO_FORMAT.split("/")) + "/best[height<=1080]"

RATE_PROMPT = """You pick MOMENTS for viral GTA 6 YouTube Shorts in the style "GTA 6 thought of everything":
the narrator says one sentence ("if you refuse to take the bag...") and then the GAME'S OWN DIALOGUE is the
payoff (a savage, funny, absurd or surprising reaction from a character or NPC).

Below are dialogue windows transcribed from gameplay of GTA 6 (speech-to-text, may contain small errors).
Rate EVERY window 1-10 for how well it works ALONE as a 4-15 s payoff clip:
 9-10: a line people would quote/comment on (savage insult, hilarious reaction, NPC reacting to something the
       player did, unexpected detail), understandable without any story context.
 7-8 : clearly funny or reactive, small context needed that one narrator sentence can give.
 1-6 : plain plot exposition, instructions ("follow me", "get in the car"), radio/TV/ambient chatter, mumble,
       mission briefing, anything that needs story knowledge, or a story SPOILER (deaths, betrayals, endings).
Also reject windows that are clearly a misheard transcription.

Return JSON: {{"moments": [{{"id": <int>, "score": <int>,
  "setup": "<what the player/character most likely did just before, one plain sentence>",
  "punchline": "<the best line, verbatim from the window>",
  "label": "<3-6 word label>", "characters": "<who talks, e.g. 'Lucia, cop' or 'NPC'>",
  "spoiler": <true|false>}}]}}
Only include windows with score >= 6.

WINDOWS:
{windows}
"""

VERIFY_PROMPT = """Each numbered item is a short GTA 6 clip: 3 frames (start, middle, end, side by side) plus its
dialogue. For EACH item say what is visibly happening and whether the guessed setup fits the picture.
Return JSON: {{"items": [{{"n": <int>, "visual": "<what the frames show, one sentence>",
  "setup_ok": <true|false>, "setup": "<corrected setup sentence that matches picture + dialogue>",
  "usable": <false if the picture is a menu, loading screen, black, a map, or unrelated to the dialogue>}}]}}

ITEMS:
{items}
"""


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def load_index() -> dict[str, Any]:
    try:
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_index(idx: dict[str, Any]) -> None:
    MOMENTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, INDEX_PATH)


# ----------------------------------------------------------------------------- 1 + 2: audio, transcript

# Own recordings of the channel owner (owner has playable GTA 6 since Dec 2026): --file PATH registers them here,
# id "own_<name>"; no licence question, everything below works on the local file instead of YouTube.
LOCAL_FILES: dict[str, Path] = {}
OWN_BASIS = "own recording by the channel owner"


def register_local(path: str) -> str:
    p = Path(path).resolve()
    if not p.is_file():
        raise SystemExit(f"Soubor neexistuje: {p}")
    vid = "own_" + (re.sub(r"[^A-Za-z0-9_-]", "", p.stem)[:24] or "rec")
    LOCAL_FILES[vid] = p
    ALLOWED_SOURCES.setdefault(vid, OWN_BASIS)
    return vid


def fetch_audio(vid: str) -> Path | None:
    SRC_DIR.mkdir(parents=True, exist_ok=True)
    if vid in LOCAL_FILES:
        out = SRC_DIR / f"{vid}.m4a"
        if not out.exists():
            print(f"  🎧 Vytahuji zvuk z {LOCAL_FILES[vid].name}...", flush=True)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(LOCAL_FILES[vid]), "-vn", "-ac", "1",
                            "-c:a", "aac", "-b:a", "96k", str(out)], check=False)
        return out if out.exists() and out.stat().st_size > 1000 else None
    have = sorted(p for p in SRC_DIR.glob(f"{vid}.*") if p.suffix in (".m4a", ".webm", ".opus", ".mp3"))
    if have:
        return have[0]
    print(f"  ⬇️ Stahuji zvuk {vid}...", flush=True)
    res = subprocess.run(["yt-dlp", "--no-playlist", "-q", "--no-warnings", "-f", "bestaudio[abr<=160]/bestaudio",
                          "-o", str(SRC_DIR / f"{vid}.%(ext)s"), f"https://www.youtube.com/watch?v={vid}"])
    have = sorted(p for p in SRC_DIR.glob(f"{vid}.*") if p.suffix in (".m4a", ".webm", ".opus", ".mp3"))
    return have[0] if res.returncode == 0 and have else None


HARVEST_WHISPER = "small.en"   # noisy game audio: base.en misheard too much; harvest runs once per source


CHUNK_SEC = 1200  # Whisper decodes a whole file into RAM: 6.8 h = 3.5 GB on a 4 GB LXC (Dec 21) -> 20 min chunks


def audio_duration(audio: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(audio)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def transcribe(vid: str, audio: Path, upto: float | None = None) -> list[dict[str, Any]]:
    """Lines rebuilt from WORD timestamps: Whisper segments over music/ambience sometimes span minutes
    (one 'line' of 493 s), and no_speech_prob was high on real NPC shouts, so neither is trusted.
    Only the first `upto` seconds are transcribed (the rest is never harvested: spoilers), in CHUNK_SEC pieces."""
    cache = SRC_DIR / f"{vid}.{HARVEST_WHISPER}.words.json"
    words = None
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(data, list):  # old format = whole video
            words = data
        elif upto is not None and float(data.get("upto") or 0) >= upto:
            words = data["words"]
    if words is None:
        from faster_whisper import WhisperModel
        import whisper_engine  # noqa: F401  (PyAV patch)
        total = audio_duration(audio)
        end = min(total, upto) if upto else total
        print(f"  📝 Prepisuji {audio.name} do {end / 60:.0f} min z {total / 60:.0f} (Whisper {HARVEST_WHISPER}, "
              f"po {CHUNK_SEC // 60} min, lokalne)...", flush=True)
        t0 = time.time()
        model = WhisperModel(HARVEST_WHISPER, device="cpu", compute_type="int8")
        words = []
        chunk = SRC_DIR / f"{vid}.chunk.wav"
        start = 0.0
        while start < end:
            length = min(CHUNK_SEC, end - start)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i",
                            str(audio), "-ac", "1", "-ar", "16000", str(chunk)], check=True)
            segs, _ = model.transcribe(str(chunk), word_timestamps=True, language="en", beam_size=1,
                                       vad_filter=True, condition_on_previous_text=False)
            words += [{"s": round(w.start + start, 2), "e": round(w.end + start, 2), "w": w.word,
                       "p": round(float(w.probability), 2)}
                      for sg in segs for w in (sg.words or []) if w.word.strip()]
            start += length
            print(f"    ... {start / 60:.0f}/{end / 60:.0f} min", flush=True)
        chunk.unlink(missing_ok=True)
        cache.write_text(json.dumps({"upto": end, "words": words}, ensure_ascii=False), encoding="utf-8")
        print(f"  -> {len(words)} slov za {time.time() - t0:.0f} s (audio {end / 60:.0f} min)", flush=True)
    lines: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []

    def flush() -> None:
        if cur:
            lines.append({"s": cur[0]["s"], "e": cur[-1]["e"], "text": "".join(w["w"] for w in cur).strip(),
                          "conf": round(sum(w["p"] for w in cur) / len(cur), 2), "words": list(cur)})
            cur.clear()
    for w in words:
        if w["e"] - w["s"] > 2.0 or w.get("p", 1) < 0.15:   # stretched / hallucinated word
            flush()
            continue
        if cur and (w["s"] - cur[-1]["e"] > 0.8 or cur[-1]["w"].rstrip().endswith((".", "!", "?"))):
            flush()
        cur.append(w)
    flush()
    return [ln for ln in lines if ln["conf"] >= 0.45]


# ----------------------------------------------------------------------------- 3: candidate windows

def candidate_windows(segs: list[dict[str, Any]], start_t: float, end_t: float) -> list[dict[str, Any]]:
    """Exchanges of consecutive lines (gap <= MAX_GAP), cut into windows of WIN_MIN-WIN_MAX seconds."""
    segs = [s for s in segs if start_t <= s["s"] <= end_t and len(s["text"]) > 1]
    groups: list[list[dict[str, Any]]] = []
    for s in segs:
        if groups and s["s"] - groups[-1][-1]["e"] <= MAX_GAP:
            groups[-1].append(s)
        else:
            groups.append([s])
    wins = []
    for g in groups:
        i = 0
        while i < len(g):
            j = i
            while j + 1 < len(g) and g[j + 1]["e"] - g[i]["s"] <= WIN_MAX:
                j += 1
            span = g[j]["e"] - g[i]["s"]
            if span >= WIN_MIN or (j > i):
                wins.append({"s": g[i]["s"], "e": g[j]["e"], "lines": [x["text"] for x in g[i:j + 1]]})
            i = j + 1 if j > i else i + 1
    return [w for w in wins if WIN_MIN <= w["e"] - w["s"] <= WIN_MAX and sum(len(x.split()) for x in w["lines"]) >= 4]


def rate_windows(client, wins: list[dict[str, Any]], batch: int = 60) -> list[dict[str, Any]]:
    from google.genai import types
    from video_narrator import _low_thinking
    rated = []
    for b0 in range(0, len(wins), batch):
        chunk = wins[b0:b0 + batch]
        text = "\n".join(f"[{b0 + k}] " + " / ".join(w["lines"]) for k, w in enumerate(chunk))
        for model in RATE_MODELS:
            try:
                res = client.models.generate_content(
                    model=model, contents=RATE_PROMPT.format(windows=text),
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2,
                                                       thinking_config=_low_thinking(model),
                                                       http_options=types.HttpOptions(timeout=180000)))
                data = json.loads((getattr(res, "text", "") or "").strip())
                if isinstance(data, list):  # flash-lite sometimes returns the bare list
                    data = {"moments": data}
                for m in data.get("moments") or []:
                    try:
                        k = int(m.get("id"))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= k < len(wins) and not m.get("spoiler"):
                        rated.append({**wins[k], **{x: m.get(x) for x in ("setup", "punchline", "label", "characters")},
                                      "score": int(m.get("score") or 0), "wid": k})
                print(f"  ⭐ okna {b0}-{b0 + len(chunk) - 1}: {model} ok", flush=True)
                break
            except Exception as exc:
                print(f"  ⚠️ hodnoceni {model} selhalo: {str(exc)[:140]}", flush=True)
    return rated


# ----------------------------------------------------------------------------- 4: download + crop

def download_moment(vid: str, s: float, e: float, out: Path, work: Path) -> bool:
    """Section with audio, 9:16 centre crop, 30 fps, AAC. Times are padded by the caller."""
    raw = work / f"{out.stem}_raw.mp4"
    for p in work.glob(f"{out.stem}_raw*"):
        p.unlink()
    a, b = max(0.0, s - 2.0), e + 2.0  # yt-dlp cuts on keyframes: take more, trim exactly below
    if vid in LOCAL_FILES:  # own recording: cut straight from the file
        raw, a = LOCAL_FILES[vid], 0.0
    else:
        res = _run(["yt-dlp", "--no-playlist", "-q", "--no-warnings", "--ffmpeg-location", FFMPEG_BIN,
                    "--download-sections", f"*{a:.2f}-{b:.2f}", "-f", WITH_AUDIO,
                    "--merge-output-format", "mp4", "-o", str(raw), "--force-overwrites",
                    f"https://www.youtube.com/watch?v={vid}"], timeout=600)
        if res.returncode != 0 or not raw.exists():
            print(f"    ⚠️ stazeni useku selhalo: {(res.stderr or '')[-200:]}", flush=True)
            return False
    # the section file starts at (about) `a`; find its real start from the container
    off = s - a
    res = _run([FFMPEG_BIN, "-y", "-nostdin", "-ss", f"{off:.2f}", "-i", str(raw), "-t", f"{e - s:.2f}",
                "-vf", "crop=w=ih*(9/16):h=ih:x=(iw-ow)/2:y=0,scale=1080:1920:force_original_aspect_ratio=increase,"
                       "crop=1080:1920,fps=30",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k", "-ar", "44100", str(out)], timeout=600)
    if vid not in LOCAL_FILES:
        try:
            raw.unlink()
        except OSError:
            pass
    if res.returncode != 0 or not out.exists() or out.stat().st_size < 100000:
        return False
    kinds = _run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(out)]).stdout
    if "audio" not in kinds:
        print("    ⚠️ usek nema zvuk - zahazuji", flush=True)
        out.unlink()
        return False
    return True


def frame_strip(src: Path, dur: float, out: Path) -> bool:
    ts = [0.5, dur / 2, max(0.5, dur - 0.6)]
    inputs = []
    for t in ts:
        inputs += ["-ss", f"{t:.2f}", "-i", str(src)]
    res = _run([FFMPEG_BIN, "-y", "-nostdin", *inputs, "-filter_complex",
                "[0:v]scale=180:320[a];[1:v]scale=180:320[b];[2:v]scale=180:320[c];[a][b][c]hstack=3",
                "-frames:v", "1", "-q:v", "5", str(out)], timeout=120)
    return res.returncode == 0 and out.exists()


def verify_visual(client, items: list[tuple[dict[str, Any], Path]]) -> dict[int, dict[str, Any]]:
    from google.genai import types
    from video_narrator import _low_thinking
    parts: list[Any] = []
    listing = []
    for n, (m, strip) in enumerate(items):
        parts.append(f"Item {n}:")
        parts.append(types.Part.from_bytes(data=strip.read_bytes(), mime_type="image/jpeg"))
        listing.append(f"{n}. dialogue: {' / '.join(m['lines'])} | guessed setup: {m.get('setup')}")
    prompt = VERIFY_PROMPT.format(items="\n".join(listing))
    for model in RATE_MODELS:
        try:
            res = client.models.generate_content(
                model=model, contents=[*parts, prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1,
                                                   media_resolution="MEDIA_RESOLUTION_LOW",
                                                   thinking_config=_low_thinking(model),
                                                   http_options=types.HttpOptions(timeout=180000)))
            data = json.loads((getattr(res, "text", "") or "").strip())
            return {int(x["n"]): x for x in data.get("items") or [] if str(x.get("n", "")).isdigit()}
        except Exception as exc:
            print(f"  ⚠️ kontrola obrazu {model} selhala: {str(exc)[:140]}", flush=True)
    return {}


def _words_in(segs: list[dict[str, Any]], s: float, e: float) -> list[dict[str, Any]]:
    """Whisper words inside [s, e], times relative to s (subtitles of the game dialogue)."""
    return [{"s": round(w["s"] - s, 2), "e": round(w["e"] - s, 2), "w": w["w"].strip()}
            for sg in segs for w in sg.get("words") or [] if s <= w["s"] and w["e"] <= e + 0.1 and w["w"].strip()]


# ----------------------------------------------------------------------------- main

def harvest(vid: str, max_moments: int = 15, until: float = 0.7, min_score: int = 7, dry: bool = False) -> int:
    if vid not in ALLOWED_SOURCES:
        raise SystemExit(f"Zdroj {vid} neni schvaleny (ALLOWED_SOURCES). Novy zdroj = souhlas vlastnika.")
    audio = fetch_audio(vid)
    if not audio:
        print("❌ Zvuk se nepodarilo stahnout.")
        return 0
    total = audio_duration(audio)
    segs = transcribe(vid, audio, upto=total * until + 30.0 if total else None)
    total = total or (segs[-1]["e"] if segs else 0.0)
    wins = candidate_windows(segs, 30.0, total * until)
    print(f"  🗨️ {len(wins)} dialogovych oken (do {until:.0%} videa, konec = spoilery)", flush=True)
    if not wins:
        return 0
    sys.path.insert(0, str(BASE_DIR))
    from harvest_gameplay_ai import load_gemini_client
    client = load_gemini_client()
    if client is None:
        return 0
    rated = [m for m in rate_windows(client, wins) if m["score"] >= min_score]
    rated.sort(key=lambda m: -m["score"])
    idx = load_index()
    taken = [(v["src_s"], v["src_e"]) for v in idx.values() if v.get("source") == vid]
    picked = []
    for m in rated:
        s, e = m["s"] - PRE_PAD, m["e"] + POST_PAD
        if any(s < b and a < e for a, b in taken):
            continue
        taken.append((s, e))
        picked.append(m)
        if len(picked) >= max_moments:
            break
    print(f"  ✅ {len(rated)} oken se skore >= {min_score}, beru {len(picked)} (bez prekryvu)", flush=True)
    for m in picked:
        print(f"    [{m['score']}] {m['s']:.0f}s {m.get('label')}: {' / '.join(m['lines'])[:120]}", flush=True)
    if dry:
        return len(picked)

    from clip_index import subtitle_crop_for
    MOMENTS_DIR.mkdir(parents=True, exist_ok=True)
    work = BASE_DIR / "temp"
    work.mkdir(exist_ok=True)
    done: list[tuple[dict[str, Any], Path]] = []
    for m in picked:
        s, e = max(0.0, m["s"] - PRE_PAD), m["e"] + POST_PAD
        out = MOMENTS_DIR / f"moment_{vid}_{int(s)}.mp4"
        if not download_moment(vid, s, e, out, work):
            continue
        m["file"], m["src_s"], m["src_e"] = out.name, round(s, 2), round(e, 2)
        m["dur"] = round(e - s, 2)
        m["speech_s"] = round(m["s"] - s, 2)     # first line, relative to the clip
        m["words"] = _words_in(segs, m["s"], m["e"] + 0.2)
        for w in m["words"]:                      # relative to the clip start, not the window
            w["s"], w["e"] = round(w["s"] + m["speech_s"], 2), round(w["e"] + m["speech_s"], 2)
        m["sub_crop"] = subtitle_crop_for(out)
        done.append((m, out))
        print(f"    ⬇️ {out.name} ({m['dur']:.1f} s, titulky hry {'oriznu ' + str(m['sub_crop']) if m['sub_crop'] else 'ne'})",
              flush=True)

    # 5. picture check in batches of 8
    for b0 in range(0, len(done), 8):
        chunk = done[b0:b0 + 8]
        strips = []
        for m, out in chunk:
            sp = work / f"{out.stem}_strip.jpg"
            frame_strip(out, m["dur"], sp)
            strips.append((m, sp))
        verdict = verify_visual(client, [(m, sp) for m, sp in strips if sp.exists()])
        for n, (m, sp) in enumerate(strips):
            v = verdict.get(n) or {}
            m["visual"] = v.get("visual", "")
            if v.get("setup") and not v.get("setup_ok", True):
                m["setup"] = v["setup"]
            m["usable"] = bool(v.get("usable", True)) if v else True
            try:
                sp.unlink()
            except OSError:
                pass

    for m, out in done:
        if not m.get("usable", True):
            print(f"    🗑️ {out.name}: obraz nesedi ({m.get('visual')}) - mazu", flush=True)
            out.unlink(missing_ok=True)
            continue
        idx[out.name] = {"source": vid, "basis": ALLOWED_SOURCES[vid], "score": m["score"], "label": m.get("label"),
                         "setup": m.get("setup"), "punchline": m.get("punchline"), "characters": m.get("characters"),
                         "lines": m["lines"], "visual": m.get("visual", ""), "src_s": m["src_s"], "src_e": m["src_e"],
                         "dur": m["dur"], "speech_s": m["speech_s"], "words": m["words"], "sub_crop": m["sub_crop"],
                         "added": int(time.time())}
    save_index(idx)
    print(f"  📚 Knihovna momentu: {len(idx)}", flush=True)
    return len(done)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", help="YouTube id of an approved source")
    ap.add_argument("--file", help="own recording (local video file with game audio)")
    ap.add_argument("--max", type=int, default=15)
    ap.add_argument("--until", type=float, default=0.7, help="ignore the end of the video (spoilers)")
    ap.add_argument("--min-score", type=int, default=7)
    ap.add_argument("--dry", action="store_true", help="only transcribe + rate, download nothing")
    a = ap.parse_args()
    if not (a.id or a.file):
        ap.error("--id nebo --file")
    harvest(register_local(a.file) if a.file else a.id, a.max, a.until, a.min_score, a.dry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
