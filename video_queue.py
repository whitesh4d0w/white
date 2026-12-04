"""
Queue of finished, QA-passed Shorts waiting for a live slot.

- A dry run that passes the quality gate writes `output/<video>.json` (metadata) next to the mp4.
- Only an explicit `venv/bin/python3 video_queue.py add output/<video>.mp4` moves it into `queue/`:
  dry runs are never published on their own.
- A live cron cycle (not --dry-run) first asks `pop_ready(history)`: the oldest valid queued video is uploaded
  instead of generating a new one (no Gemini cost). Invalid items stay (or expire after QUEUE_MAX_AGE_DAYS).

- Reserve (`"reserve": true`, made by auto_bot after a live upload when none is waiting): never goes out in the
  normal queue order, only when a live slot could not produce a video (QA failed twice, Gemini 402, crash),
  so the channel gets its two Shorts a day (owner, 2026-12-04).

CLI:  list | add PATH.mp4 | remove PATH.mp4
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QUEUE_DIR = os.path.join(BASE_DIR, "queue")
QUEUE_MAX_AGE_DAYS = 7
MIN_SCORE = 7


def _sidecar(mp4: str) -> str:
    return os.path.splitext(mp4)[0] + ".json"


def write_sidecar(mp4: str, meta: dict[str, Any]) -> str:
    path = _sidecar(mp4)
    data = dict(meta)
    data.setdefault("created", int(time.time()))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    return path


def _load_meta(mp4: str) -> dict[str, Any] | None:
    try:
        with open(_sidecar(mp4), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def probe_ok(mp4: str, expected: float | None = None) -> tuple[bool, str]:
    """Video + audio stream present and (if known) duration within 1.5 s of the expected one."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                              "-of", "json", mp4], capture_output=True, text=True, timeout=30).stdout
        info = json.loads(out or "{}")
    except Exception as exc:
        return False, f"ffprobe selhal: {exc}"
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    if not {"video", "audio"} <= kinds:
        return False, f"chybi stopa ({sorted(kinds)})"
    dur = float((info.get("format") or {}).get("duration") or 0)
    if expected and abs(dur - float(expected)) > 1.5:
        return False, f"delka {dur:.1f} s neodpovida ({expected} s)"
    return True, f"{dur:.1f} s"


def list_items() -> list[tuple[str, dict[str, Any]]]:
    if not os.path.isdir(QUEUE_DIR):
        return []
    items = []
    for name in os.listdir(QUEUE_DIR):
        if name.endswith(".mp4"):
            path = os.path.join(QUEUE_DIR, name)
            items.append((path, _load_meta(path) or {}))
    return sorted(items, key=lambda it: it[1].get("queued", 0))


def add(mp4: str, reserve: bool = False) -> str:
    mp4 = os.path.abspath(mp4)
    meta = _load_meta(mp4)
    if not meta:
        raise SystemExit(f"Chybi metadata {_sidecar(mp4)} (vznikaji jen u dry-runu, ktery prosel QA).")
    score = (meta.get("qa") or {}).get("score")
    if not meta.get("title") or score is None or score < MIN_SCORE:
        raise SystemExit(f"Video nesplnuje QA (skore {score}) - do fronty ho nepridam.")
    ok, why = probe_ok(mp4, meta.get("duration"))
    if not ok:
        raise SystemExit(f"Render neni v poradku: {why}")
    os.makedirs(QUEUE_DIR, exist_ok=True)
    dest = os.path.join(QUEUE_DIR, os.path.basename(mp4))
    meta["queued"] = int(time.time())
    if reserve:
        meta["reserve"] = True
    shutil.move(mp4, dest)
    write_sidecar(dest, meta)
    try:
        os.remove(_sidecar(mp4))
    except OSError:
        pass
    return dest


def remove(mp4: str) -> None:
    for p in (mp4, _sidecar(mp4)):
        try:
            os.remove(p)
        except OSError:
            pass


def has_reserve(max_age_days: float = QUEUE_MAX_AGE_DAYS - 1) -> bool:
    """A reserve video exists that will still be valid for at least a day."""
    now = time.time()
    return any(m.get("reserve") and now - float(m.get("created", 0)) < max_age_days * 86400
               for _, m in list_items())


def pop_ready(history: list[dict] | None, reserve: bool = False) -> tuple[str, dict[str, Any]] | None:
    """Oldest queued video that may go out now; expired items are deleted. Does not remove the returned item
    (call remove() after a successful upload). reserve=False skips reserve videos; reserve=True returns only
    a reserve video and blocks it only when the very same title already went out (a slot must not stay empty)."""
    from video_narrator import recent_title_patterns, title_pattern
    try:
        from trend_engine import _similar
    except Exception:  # pragma: no cover
        _similar = lambda a, b: a.strip().lower() == b.strip().lower()  # noqa: E731
    blocked = recent_title_patterns(history, include_output=False)
    now = time.time()
    recent = [h for h in (history or []) if isinstance(h, dict) and now - float(h.get("time", 0)) < 72 * 3600]
    for path, meta in list_items():
        title = meta.get("title", "")
        if now - float(meta.get("created", now)) > QUEUE_MAX_AGE_DAYS * 86400:
            print(f"📦 Fronta: '{title}' je starsi nez {QUEUE_MAX_AGE_DAYS} dni - mazu.")
            remove(path)
            continue
        if not title:
            print(f"📦 Fronta: {os.path.basename(path)} nema metadata - preskakuji.")
            continue
        if bool(meta.get("reserve")) != reserve:
            continue
        if reserve:
            if any(_similar(title, h.get("title") or "") for h in (history or []) if isinstance(h, dict)):
                print(f"📦 Rezerva: '{title}' uz vysla - mazu.")
                remove(path)
                continue
            ok, why = probe_ok(path, meta.get("duration"))
            if not ok:
                print(f"📦 Rezerva: '{title}' - {why}, mazu.")
                remove(path)
                continue
            return path, meta
        pat = title_pattern(title)
        if pat and pat in blocked:
            print(f"📦 Fronta: '{title}' - vzor titulku '{pat}' byl pouzit nedavno, zatim ceka.")
            continue
        topic = meta.get("topic") or title
        if any(_similar(topic, h.get("topic") or "") or _similar(title, h.get("title") or "") for h in recent):
            print(f"📦 Fronta: '{title}' - podobne tema vyslo za poslednich 72 h, zatim ceka.")
            continue
        ok, why = probe_ok(path, meta.get("duration"))
        if not ok:
            print(f"📦 Fronta: '{title}' - {why}, mazu.")
            remove(path)
            continue
        return path, meta
    return None


def _main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "list"
    if cmd == "add" and len(argv) > 2:
        print("Pridano do fronty:", add(argv[2]))
    elif cmd == "remove" and len(argv) > 2:
        remove(os.path.abspath(argv[2]))
        print("Odebrano.")
    elif cmd == "list":
        items = list_items()
        if not items:
            print("Fronta je prazdna.")
        for path, meta in items:
            print(f"- {meta.get('title', '?')} | skore {(meta.get('qa') or {}).get('score')} | "
                  f"{meta.get('duration')} s | {os.path.basename(path)}" + (" | REZERVA" if meta.get("reserve") else ""))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
