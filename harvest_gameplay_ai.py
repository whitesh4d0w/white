#!/usr/bin/env python3
"""
GTA 6 gameplay harvester (budget edition).

Pipeline:
  1. Plan candidate timestamps across the video (oversampled, so we can throw bad ones away).
  2. Get one small frame per candidate:
       --mode full      download the whole video once (video only, <=1080p) and cut locally  [default]
       --mode sections  download only short sections with yt-dlp (no big file on disk)
  3. FREE local filter (ffmpeg, no AI): drop cinematic cutscenes (letterbox bars) and black/blank frames.
  4. CHEAP batch tagging: up to --batch frames per Gemini request on a cheap model
     (flash-lite / hydrogen first). One request instead of one per clip.
  5. Crop the accepted candidates to 9:16 (no audio) into downloads/broll/.

Usage (same as before, new options are optional):
  venv/bin/python3 -u harvest_gameplay_ai.py --url URL --clips 30
  venv/bin/python3 -u harvest_gameplay_ai.py --url URL --clips 30 --mode sections
  venv/bin/python3 -u harvest_gameplay_ai.py --url URL --clips 40 --oversample 4 --until 0.6
"""
import os, sys, json, re, time, shutil, argparse, subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
BROLL_DIR = DOWNLOADS_DIR / "broll"
TEMP_DIR = BASE_DIR / "temp"

for d in [DOWNLOADS_DIR, BROLL_DIR, TEMP_DIR]:
    d.mkdir(parents=True, exist_ok=True)

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "ffprobe"

CATEGORIES = ["water", "police", "cars", "heist", "city"]

# Frame tagging is an easy task: cheapest models first, strong ones only as a fallback.
# (Script writing in video_narrator.py keeps the best-first order.)
TAG_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
]

MIN_FREE_GB_FOR_FULL = 12.0

TAG_PROMPT = """You get {n} GTA 6 frames, numbered 0..{last}. Classify EACH frame into EXACTLY ONE category:
- 'cutscene': cinematic story scene (letterbox bars, no HUD/minimap, dialogue close-up, scripted camera),
  also pause menus, map screens, phone screens, loading screens, black or blurry frames
- 'water': ocean, boats, swamps, beach, flood, jet skis
- 'police': police cruisers, sirens, helicopters, cop pursuits
- 'cars': driving, drifting, car customization, motorbikes, supercars
- 'heist': gunfights, weapons, aiming, robberies, store stick-ups, explosions
- 'city': streets, pedestrians, skyscrapers, clubs, malls, motels

Return ONLY valid JSON: {{"results": [{{"i": 0, "category": "..."}}, ...]}} with exactly {n} entries."""


# --------------------------------------------------------------------------- helpers

def load_gemini_client():
    env_file = BASE_DIR / ".env"
    key = ""
    if env_file.exists():
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith("GEMINI_API_KEY="):
                    key = line.strip().split("=", 1)[1].strip('"').strip("'")
    if not key:
        key = os.getenv("GEMINI_API_KEY", "")
    if not key:
        print("❌ GEMINI_API_KEY nenalezen (.env / prostredi).")
        return None
    try:
        from google import genai
        return genai.Client(api_key=key)
    except Exception as e:
        print(f"❌ Nelze nacist google-genai ({e}). Spoustis to pres venv/bin/python3?")
        return None


def _hms(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 3600:02d}:{(t % 3600) // 60:02d}:{t % 60:02d}"


def _run(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def extract_frame(src: str, at: float, out: Path) -> bool:
    """Small JPEG (480px wide) - plenty for tagging and far fewer image tokens."""
    res = _run([FFMPEG_BIN, "-y", "-nostdin", "-ss", f"{at:.2f}", "-i", src, "-frames:v", "1",
                "-vf", "scale=480:-2", "-q:v", "4", str(out)], timeout=120)
    return res.returncode == 0 and out.exists() and out.stat().st_size > 2000


def local_prefilter(src: str, at: float, duration: float) -> str | None:
    """
    Free, no-AI checks on the candidate window. Returns a reject reason or None (= keep).
      - letterbox: cinematic cutscenes have black bars top+bottom
      - dark: black / fade frames
    """
    res = _run([FFMPEG_BIN, "-nostdin", "-ss", f"{at:.2f}", "-i", src, "-t", f"{min(duration, 2.0):.2f}",
                "-vf", "cropdetect=limit=24:round=2:reset=0,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
                "-an", "-f", "null", "-"], timeout=120)
    log = res.stderr or ""
    crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", log)
    dims = re.search(r"Stream #0:\d+.*Video:.* (\d{3,5})x(\d{3,5})", log)
    if crops and dims:
        full_h = int(dims.group(2))
        crop_h = int(crops[-1][1])
        if full_h > 0 and crop_h < 0.86 * full_h:
            return "letterbox"
    yavg = [float(x) for x in re.findall(r"lavfi\.signalstats\.YAVG=([\d.]+)", log)]
    if yavg and (sum(yavg) / len(yavg)) < 28:  # 16 = video black (limited range)
        return "dark"
    return None


def crop_to_broll(src: str, at: float, duration: float, out: Path) -> bool:
    res = _run([FFMPEG_BIN, "-y", "-nostdin", "-ss", f"{at:.2f}", "-i", src, "-t", f"{duration:.2f}", "-an",
                "-vf", "crop=w=ih*(9/16):h=ih:x=(iw-ow)/2:y=0,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)], timeout=300)
    return res.returncode == 0 and out.exists() and out.stat().st_size > 50000


# --------------------------------------------------------------------------- Gemini batch tagging

class TagStats:
    requests = 0


def tag_batch(client, frames: list[Path]) -> list[str] | None:
    """One Gemini request for many frames. Returns a category/'skip' per frame, or None if no model answered."""
    from google.genai import types
    try:
        from video_narrator import is_model_unavailable_for_key
    except Exception:
        is_model_unavailable_for_key = lambda e: ("404" in e or "403" in e or "limit: 0" in e.lower())

    contents = [TAG_PROMPT.format(n=len(frames), last=len(frames) - 1)]
    for idx, fp in enumerate(frames):
        contents.append(f"Frame {idx}:")
        contents.append(types.Part.from_bytes(data=fp.read_bytes(), mime_type="image/jpeg"))

    for model_name in TAG_MODELS:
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
                out = ["skip"] * len(frames)
                got = 0
                for it in items:
                    i = int(it.get("i", -1))
                    cat = str(it.get("category", "")).lower().strip()
                    if 0 <= i < len(frames):
                        out[i] = "skip" if cat == "cutscene" else (cat if cat in CATEGORIES else "skip")
                        got += 1
                if got < max(1, int(len(frames) * 0.8)):
                    raise ValueError(f"model vratil jen {got}/{len(frames)} vysledku")
                print(f"    🧠 {len(frames)} snimku otagovano 1 requestem ({model_name})")
                return out
            except Exception as e:
                msg = str(e)
                if is_model_unavailable_for_key(msg):
                    print(f"    -> {model_name} neni pro klic dostupny ({msg[:80]}), zkousim dalsi.")
                    break
                print(f"    ⚠️ {model_name} pokus {attempt}: {msg[:140]}")
                time.sleep(3 * attempt)
    return None


# --------------------------------------------------------------------------- main pipeline

def get_info(url: str) -> dict | None:
    res = _run(["yt-dlp", "--dump-json", "--no-playlist", url], timeout=180)
    if res.returncode != 0:
        print(f"Chyba yt-dlp (info): {res.stderr[-400:]}")
        return None
    return json.loads(res.stdout)


def download_full(url: str, out_base: Path) -> Path | None:
    print("    ⬇️ Stahuji cele video (jen obraz, max 1080p)...")
    res = subprocess.run([
        "yt-dlp", "--no-playlist", "--ffmpeg-location", FFMPEG_BIN,
        "-f", "bestvideo[height<=1080][ext=mp4]/bestvideo[height<=1080]",
        "-o", str(out_base) + ".%(ext)s", "--force-overwrites", url,
    ])
    files = sorted(TEMP_DIR.glob(out_base.name + ".*"), key=lambda p: p.stat().st_size, reverse=True)
    if res.returncode != 0 or not files:
        return None
    return files[0]


def download_section(url: str, start: float, duration: float, out: Path) -> bool:
    res = _run([
        "yt-dlp", "--ffmpeg-location", FFMPEG_BIN,
        "--download-sections", f"*{_hms(start)}-{_hms(start + duration + 1)}",
        "-f", "bestvideo[height<=1080][ext=mp4]/bestvideo[height<=1080]/best[height<=1080]",
        "-o", str(out), "--force-overwrites", url,
    ], timeout=300)
    return res.returncode == 0 and out.exists() and out.stat().st_size > 100000


def harvest_gameplay(url: str, num_clips: int = 25, clip_duration: float = 4.5, mode: str = "full",
                     oversample: float = 0.0, until: float = 0.95, batch: int = 20, keep_source: bool = False):
    client = load_gemini_client()
    if not client:
        return
    print("=" * 65)
    print("🎬 GAMEPLAY HARVESTER (usporna verze)")
    print(f"URL: {url}\nCil: {num_clips} klipu | rezim: {mode} | batch: {batch} snimku/request")
    print("=" * 65)

    info = get_info(url)
    if not info:
        return
    total = float(info.get("duration") or 0)
    source_id = re.sub(r"[^A-Za-z0-9_-]", "", str(info.get("id", "yt")))[:16] or "yt"
    print(f"-> '{info.get('title')}' ({_hms(total)})")

    if mode == "full":
        free_gb = shutil.disk_usage(TEMP_DIR).free / 1e9
        if free_gb < MIN_FREE_GB_FOR_FULL:
            print(f"⚠️ Na disku je jen {free_gb:.1f} GB volnych, prepinam na --mode sections.")
            mode = "sections"
    if oversample <= 0:
        oversample = 3.0 if mode == "full" else 1.3

    n_cand = max(num_clips, int(round(num_clips * oversample)))
    start_t = min(600.0, total * 0.05)
    end_t = max(start_t + 60.0, total * min(max(until, 0.1), 0.98)) - clip_duration
    step = (end_t - start_t) / (n_cand + 1)
    timestamps = [start_t + (i + 1) * step for i in range(n_cand)]
    print(f"-> {n_cand} kandidatu mezi {_hms(start_t)} a {_hms(end_t)}")

    ts_now = int(time.time())
    work = TEMP_DIR / f"harvest_{source_id}_{ts_now}"
    work.mkdir(parents=True, exist_ok=True)
    full_src: Path | None = None
    stats = {"letterbox": 0, "dark": 0, "ai_cutscene": 0, "download_fail": 0}
    saved: list[str] = []

    try:
        # ---- 1) sources + frames
        cands = []  # dicts: t, src (path str), frame
        if mode == "full":
            full_src = download_full(url, TEMP_DIR / f"full_{source_id}_{ts_now}")
            if not full_src:
                print("❌ Stazeni celeho videa selhalo, zkus --mode sections.")
                return
            print(f"    ✅ Stazeno: {full_src.stat().st_size / 1e9:.2f} GB")
            for i, t in enumerate(timestamps):
                cands.append({"t": t, "src": str(full_src), "i": i})
        else:
            for i, t in enumerate(timestamps):
                sec = work / f"sec_{i:04d}.mp4"
                print(f"  [{i + 1:03d}/{n_cand}] usek {_hms(t)}...", flush=True)
                if download_section(url, t, clip_duration, sec):
                    cands.append({"t": 0.0, "src": str(sec), "i": i, "orig_t": t})
                else:
                    stats["download_fail"] += 1

        # ---- 2) free local filter
        print(f"\n[filtr zdarma] kontroluji {len(cands)} kandidatu (cerne pruhy / tma)...")
        kept = []
        for c in cands:
            reason = local_prefilter(c["src"], c["t"], clip_duration)
            if reason:
                stats[reason] += 1
                continue
            frame = work / f"f_{c['i']:04d}.jpg"
            if extract_frame(c["src"], c["t"] + clip_duration / 2.0, frame):
                c["frame"] = frame
                kept.append(c)
        print(f"    -> zbyva {len(kept)} (letterbox: {stats['letterbox']}, tma: {stats['dark']})")

        # ---- 3) batch AI tagging (only as many as needed, spread across the video)
        accepted = []
        pos = 0
        while pos < len(kept) and len(accepted) < num_clips:
            chunk = kept[pos:pos + batch]
            pos += batch
            cats = tag_batch(client, [c["frame"] for c in chunk])
            if cats is None:
                print("❌ Zadny Gemini model neodpovedel - koncim, nic neukladam neotagovane.")
                break
            for c, cat in zip(chunk, cats):
                if cat == "skip":
                    stats["ai_cutscene"] += 1
                else:
                    c["cat"] = cat
                    accepted.append(c)
        if len(accepted) > num_clips:
            stride = len(accepted) / num_clips
            accepted = [accepted[int(k * stride)] for k in range(num_clips)]

        # ---- 4) crop to 9:16 into the library
        print(f"\n[strih] ukladam {len(accepted)} klipu do B-rollu...")
        for c in accepted:
            out_name = f"{c['cat']}_{source_id}_{ts_now}_{c['i']:04d}.mp4"
            if crop_to_broll(c["src"], c["t"], clip_duration, BROLL_DIR / out_name):
                saved.append(out_name)
                print(f"    ✅ {out_name}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if full_src and full_src.exists() and not keep_source:
            full_src.unlink()
            print("🧹 Zdrojove video smazano z disku.")

    print("\n" + "=" * 65)
    print(f"🎉 Ulozeno {len(saved)} klipu | Gemini requestu: {TagStats.requests}")
    print(f"   Vyrazeno zdarma: letterbox {stats['letterbox']}, tma {stats['dark']} | "
          f"AI cutscena/menu: {stats['ai_cutscene']} | chyba stazeni: {stats['download_fail']}")
    print("=" * 65)

    try:
        from sync_broll import run_sync
        run_sync()
    except Exception as e:
        print(f"Statistika: {e}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="GTA 6 gameplay harvester (budget edition)")
    p.add_argument("--url", default="https://www.youtube.com/watch?v=FE0rJicoBXU")
    p.add_argument("--clips", type=int, default=30, help="kolik klipu ulozit")
    p.add_argument("--mode", choices=["full", "sections"], default="full",
                   help="full = stahnout cele video a kouskovat lokalne (default), sections = jen useky")
    p.add_argument("--oversample", type=float, default=0.0,
                   help="kandidatu na 1 ulozeny klip (default 3 u full, 1.3 u sections)")
    p.add_argument("--until", type=float, default=0.95,
                   help="brat jen z prvni casti videa (0.6 = prvnich 60 %%, mene spoileru)")
    p.add_argument("--batch", type=int, default=20, help="snimku na 1 Gemini request")
    p.add_argument("--duration", type=float, default=4.5, help="delka klipu v sekundach")
    p.add_argument("--keep-source", action="store_true", help="u --mode full nemazat stazene video")
    a = p.parse_args()
    harvest_gameplay(a.url, num_clips=a.clips, clip_duration=a.duration, mode=a.mode,
                     oversample=a.oversample, until=a.until, batch=max(1, min(a.batch, 40)),
                     keep_source=a.keep_source)
