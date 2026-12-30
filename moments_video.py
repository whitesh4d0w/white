"""
moments_video.py - the MOMENTS format (test started 2026-12-03, rollback point: git tag pre-moments).

Instead of narrating facts over silent B-roll, the narrator sets up 2 real game moments in one sentence each
and the GAME'S OWN DIALOGUE is the payoff (format of "GTA VI Thought of EVERYTHING", 1.47M views):

    narrator: "GTA 6 characters have zero filter. Like when Lucia's boyfriend wants to drive..."
    game:     "He drives like a bitch, so... worse than my abuela, she has cataracts."

Moments come from harvest_moments.py (downloads/moments/, approved sources only). One text call writes the
script, one cheap call reviews it (QA gate needs a score >= 7), TTS is the same as the main pipeline.
Returns the same dict shape as video_narrator.create_narrated_video_sequence, so auto_bot renders, checks
and uploads it the same way (length_variant = "moments").
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import time
from typing import Any

from google.genai import types

import video_narrator as vn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MOMENTS_DIR = os.path.join(BASE_DIR, "downloads", "moments")
INDEX_PATH = os.path.join(MOMENTS_DIR, "moments_index.json")
MOMENTS_PER_VIDEO = 2         # 3 moments = 48-52 s and only ~51-57 % viewed (Dec 3-7); 2 -> ~30 s
MIN_FREE_MOMENTS = MOMENTS_PER_VIDEO
CANDIDATES = 8
GAP_AFTER_NARRATION = 0.35   # breath between the narrator's setup and the game line
GAME_DUCK = 0.12             # game audio volume under the narrator
MAX_TOTAL = 40.0             # seconds incl. CTA (QA bound for "moments" is 62)
TEASER_MAX = 3.2             # cold open length when COLD_OPEN is on
# Cold open (last punchline first + "How did we get there?") was live 2026-12-21..30: engaged share of moments
# fell from a median ~57 % (Dec 3-18, 51-64 %) to ~43 % (28-50 %, 7 videos) -> off. Code kept for later tests.
COLD_OPEN = False

_PROFANITY = re.compile(r"\b(fuck\w*|shit\w*|bitch\w*|cunt\w*|motherfuck\w*|asshole\w*|dick\w*)\b", re.I)

SCRIPT_PROMPT = """You write a viral GTA 6 YouTube Short in the format "GTA 6 characters have no filter":
the narrator sets up a real game moment in ONE short sentence, then the GAME'S OWN DIALOGUE plays as the payoff.
The viewer hears the game line right after your sentence, so your sentence must make them WANT to hear it.

MOMENTS you can use (id | what is on screen | the game dialogue that plays after your sentence):
{moments}

Pick exactly {n} moments. Strong first, the funniest / most savage line LAST.

Write:
- "lines": one narrator line per picked moment, in your order.
  * Line 1 = a hook that makes people stay + the setup of moment 1, max 20 words. The hook is a bold, concrete
    claim about the whole video, e.g. "GTA 6 characters have zero filter. Like when..." / "Nobody in GTA 6 is
    normal. Listen to this guy..." (write your own, don't copy). Never open with "How did we get there?".
  * Lines 2+: max 14 words, a natural transition ("Then", "And", "But it gets worse", "Even crazier") + the setup.
  * Sound like a friend showing you clips: contractions, plain words, no "Number 1", no "In GTA 5...".
  * NEVER say or paraphrase the punchline or the answer - the game says it. Stop right before it
    ("...and her answer is brutal." / "...listen to what he says.").
  * Only describe what is in "what is on screen" / the dialogue. Do not invent names, missions or places.
- "title": max 55 characters, curiosity without lying (no "leak", no ALL CAPS words except GTA). It must not
  reveal a punchline. Name the CONCRETE situation of the best moment (who + where/what), e.g. "This GTA 6 Cop Did
  Not Expect That Answer" - NOT a generic "GTA 6 characters have no filter" line.
  These titles were already used, do NOT reuse or paraphrase them: {recent_titles}
- "hook_text": 2-4 words on screen during the first second (e.g. "ZERO FILTER").
- "description": 1-2 sentences + one question for the comments. No hashtags.
Return JSON: {{"order": [ids], "lines": ["..."], "title": "...", "hook_text": "...", "description": "..."}}
{feedback}"""

REVIEW_PROMPT = """You are a strict YouTube Shorts editor. This GTA 6 Short plays real game dialogue as the
payoff after each narrator line. Rate it BEFORE it is recorded.

TITLE: {title}
ON-SCREEN HOOK: {hook_text}
{beats}

Score 1-10 (7 = good enough to publish). Check:
1. Line 1 hooks in the first 2 seconds with a concrete claim; nobody swipes.
2. No narrator line gives away its punchline (the game must deliver it).
3. Each narrator line fits its moment (screen + dialogue) and invents nothing.
4. Sounds like a human talking (contractions, flow, transitions). Robotic or listy = max 6.
5. The game lines are actually funny / savage / surprising and the best one comes last.
6. The title is true and does not spoil a punchline. It should name ONE concrete moment (who + where/what): that is
   wanted, so never lower the score because the title leaves the other moment out and never ask for a broader or
   generic title ("NPCs are unhinged", "no filter", "zero chill").
Return JSON: {{"score": <int>, "problems": ["<concrete fix>", ...]}}"""


class MomentsUnavailable(vn.VideoNarratorError):
    pass


# ----------------------------------------------------------------------------- library

def load_index() -> dict[str, Any]:
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def used_moments(history: list[dict] | None) -> set[str]:
    out = set()
    for h in history or []:
        if isinstance(h, dict):
            out.update(c for c in h.get("used_clips") or [] if str(c).startswith("moment_"))
    out.update(_output_used())
    return out


def _output_used() -> set[str]:
    """Moments in renders still waiting in output/ or queue/ (dry runs) - not used twice."""
    names = set()
    for d in (os.path.join(BASE_DIR, "output"), os.path.join(BASE_DIR, "queue")):
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if f.endswith(".json"):
                try:
                    with open(os.path.join(d, f), encoding="utf-8") as fh:
                        names.update(c for c in json.load(fh).get("used_clips") or [] if str(c).startswith("moment_"))
                except (OSError, ValueError):
                    pass
    return names


_EXPLICIT = re.compile(r"\b(suck\w*|cock\w*|puss(y|ies)|cum|blowjob\w*|jerk\w* off|tits?|porn\w*|rape\w*)\b", re.I)


def is_explicit(m: dict[str, Any]) -> bool:
    return bool(_EXPLICIT.search(" ".join(m.get("lines") or [])))


_GENERIC_TITLE = re.compile(r"\b(zero|no) (filter|chill)\b|hold nothing back|say (whatever|the wildest)|"
                            r"have no chill|unhinged|wildest things", re.I)
_STOP = {"gta", "6", "the", "a", "an", "this", "these", "in", "of", "and", "is", "are", "have", "has", "to", "your",
         "you", "when", "how", "why", "goes", "go", "s"}


def stale_title(title: str, used_titles: list[str]) -> str:
    """Reason why a moments title repeats the channel (generic 'no filter' family or >= 60 % word overlap), else ''.
    Dec 2026: the prompt rule alone still gave 'Zero Chill' / 'Zero Filter' after 4 'no filter' titles."""
    if _GENERIC_TITLE.search(title or ""):
        return "generic 'no filter / zero chill' family"
    words = {w for w in re.findall(r"[a-z0-9]+", (title or "").lower()) if w not in _STOP}
    for old in used_titles:
        ow = {w for w in re.findall(r"[a-z0-9]+", old.lower()) if w not in _STOP}
        if words and ow and len(words & ow) / min(len(words), len(ow)) >= 0.6:
            return f"too close to the used title \"{old}\""
    return ""


def free_moments(history: list[dict] | None) -> list[tuple[str, dict[str, Any]]]:
    used = used_moments(history)
    return [(k, v) for k, v in load_index().items()
            if k not in used and os.path.isfile(os.path.join(MOMENTS_DIR, k)) and not is_explicit(v)]


def available(history: list[dict] | None) -> bool:
    return len(free_moments(history)) >= MIN_FREE_MOMENTS


def want_moments(history: list[dict] | None, learning: dict[str, Any] | None = None) -> bool:
    """Every other video while the test runs; never twice in a row. Once analytics has settled moments videos,
    their weight vs the narrated formats sets the share (20-80 %)."""
    if not available(history):
        return False
    last = next((h for h in reversed(history or []) if isinstance(h, dict)), {})
    if last.get("length_variant") == "moments":
        return False
    w = (learning or {}).get("length_weights") or {}
    if "moments" not in w:
        return True
    others = [float(w[k]) for k in ("short", "long") if k in w] or [1.0]
    wm, wo = float(w["moments"]), sum(others) / len(others)
    p = max(0.2, min(0.8, wm / (wm + wo) * 1.6))  # equal weights -> 0.8 of the allowed slots (= every other video)
    return random.random() < p


def mask_profanity(text: str) -> str:
    return _PROFANITY.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), text or "")


# ----------------------------------------------------------------------------- script

def _json_call(client, models: list[str], contents: Any, temperature: float) -> tuple[dict[str, Any], str]:
    last = ""
    for model in models:
        try:
            res = client.models.generate_content(
                model=model, contents=contents,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=temperature,
                                                   thinking_config=vn._low_thinking(model),
                                                   http_options=types.HttpOptions(timeout=120000)))
            return json.loads((getattr(res, "text", "") or "").strip()), model
        except Exception as exc:
            if vn.is_billing_exhausted(str(exc)):
                raise vn.BillingExhaustedError(f"Gemini kredit vycerpan (402): {str(exc)[:160]}")
            last = str(exc)[:140]
            print(f"   [Momenty] {model} selhal: {last}", flush=True)
    raise vn.VideoNarratorError(f"Zadny model nenapsal scenar momentu ({last})")


def _moment_line(i: int, m: dict[str, Any]) -> str:
    return (f"{i} | {m.get('visual') or m.get('setup') or '?'} (setup: {m.get('setup') or '?'}) | "
            f"\"{' / '.join(m.get('lines') or [])}\"")


def write_script(client, cands: list[tuple[str, dict[str, Any]]], feedback: str = "",
                 recent_titles: list[str] | None = None) -> tuple[dict[str, Any], str]:
    listing = "\n".join(_moment_line(i, m) for i, (_, m) in enumerate(cands))
    used = "; ".join(f'"{t}"' for t in (recent_titles or [])[-12:]) or "(none)"
    prompt = SCRIPT_PROMPT.format(moments=listing, n=MOMENTS_PER_VIDEO, recent_titles=used,
                                  feedback=("\nAN EDITOR REJECTED THE LAST DRAFT. Fix this:\n" + feedback) if feedback else "")
    data, model = _json_call(client, vn.SCRIPT_MODELS[:3], prompt, 0.8)
    order = []
    for x in data.get("order") or []:
        try:
            k = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= k < len(cands) and k not in order:
            order.append(k)
    lines = [vn._clean_narration_text(str(x)) for x in data.get("lines") or []]
    if len(order) != MOMENTS_PER_VIDEO or len(lines) != len(order) or not all(lines):
        raise vn.VideoNarratorError(f"Scenar momentu ma spatny tvar (order {order}, {len(lines)} vet)")
    data["order"], data["lines"] = order, lines
    return data, model


def review(client, data: dict[str, Any], cands: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    beats = "\n".join(
        f"MOMENT {n + 1}: on screen: {cands[k][1].get('visual') or cands[k][1].get('setup')}\n"
        f"  narrator: \"{line}\"\n  game then says: \"{' / '.join(cands[k][1].get('lines') or [])}\""
        for n, (k, line) in enumerate(zip(data["order"], data["lines"])))
    hard = []
    if len(data["lines"][0].split()) > 22:
        hard.append("Line 1 is too long (max 20 words).")
    hard += [f"Line {n + 1} is too long (max 14 words)." for n, ln in enumerate(data["lines"][1:], 1)
             if len(ln.split()) > 16]
    for n, (k, line) in enumerate(zip(data["order"], data["lines"])):
        punch = vn._clean_narration_text(str(cands[k][1].get("punchline") or "")).lower()
        if punch and len(punch) > 12 and punch[:24] in line.lower():
            hard.append(f"Line {n + 1} quotes the punchline - the game must say it, not the narrator.")
    score, probs = None, []
    try:
        res, model = _json_call(client, vn.UTILITY_MODELS[:2],
                                REVIEW_PROMPT.format(title=data.get("title", ""), hook_text=data.get("hook_text", ""),
                                                     beats=beats), 0.1)
        score = max(1, min(10, int(round(float(res.get("score"))))))
        probs = [str(p) for p in res.get("problems") or [] if str(p).strip()][:5]
        print(f"   [Momenty] kontrola: skore {score}/10 ({model})", flush=True)
    except vn.BillingExhaustedError:
        raise
    except Exception as exc:
        print(f"   [Momenty] kontrola selhala: {str(exc)[:120]}", flush=True)
    for h in hard:
        print(f"   [Momenty] pravidlo: {h}", flush=True)
    ok = not hard and score is not None and score >= vn.SCRIPT_REVIEW_MIN_SCORE
    return {"ok": ok, "score": score if score is not None else 0, "scored_by_model": score is not None,
            "problems": hard + (probs if (score or 0) < vn.SCRIPT_REVIEW_MIN_SCORE else []), "hard": hard}


# ----------------------------------------------------------------------------- render

def _ff(cmd: list[str], what: str, timeout: int = 300) -> None:
    res = subprocess.run([vn.FFMPEG_BIN, "-y", "-nostdin", *cmd], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise vn.VideoNarratorError(f"ffmpeg ({what}) selhal: {(res.stderr or '')[-400:]}")


def _frames(sec: float) -> float:
    return round(sec * vn.FPS) / float(vn.FPS)


def letterbox(src: str) -> tuple[float, float]:
    """(top, bottom) black bars of cinematic cutscenes as fractions of the height (cropdetect, local)."""
    res = subprocess.run([vn.FFMPEG_BIN, "-nostdin", "-i", src, "-an", "-vf", "fps=2,cropdetect=limit=24:round=2:reset=0",
                          "-f", "null", "-"], capture_output=True, text=True, timeout=120)
    found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", res.stderr or "")
    dims = re.search(r"Video:.* (\d{3,5})x(\d{3,5})", res.stderr or "")
    if not found or not dims:
        return 0.0, 0.0
    H = float(dims.group(2))
    _, h, _, y = (int(v) for v in found[-1])
    top, bottom = y / H, (H - y - h) / H
    if top > 0.15 or bottom > 0.15:  # a dark scene, not bars
        return 0.0, 0.0
    return round(top, 4), round(bottom, 4)


def frame_crop_filter(top: float, bottom: float) -> str:
    """Cut `top`/`bottom` of the height (bars, burned-in subtitles), same share from the sides -> still 9:16."""
    top, bottom = max(0.0, top), max(0.0, bottom)
    k = 1.0 - top - bottom
    if k >= 0.995 or k < 0.6:
        return ""
    return f"crop=trunc(iw*{k:.4f}/2)*2:trunc(ih*{k:.4f}/2)*2:(iw-ow)/2:trunc(ih*{top:.4f}),"


def render_segment(src: str, start: float, freeze: float, length: float, sub_crop: Any, narration_wav: str | None,
                   duck_until: float, out_mp4: str, out_wav: str, game_audio: bool = True) -> None:
    """One timeline piece: video (picture from `src` at `start`, first frame held `freeze` s) + mono WAV with
    the game audio (ducked under the narrator until `duck_until`) mixed with the narration from t=0."""
    top, bottom = letterbox(src)
    try:
        bottom = max(bottom, float(sub_crop) + 0.03 if sub_crop else 0.0)  # 2-line subtitles sit higher
    except (TypeError, ValueError):
        pass
    vf = (f"{frame_crop_filter(top, bottom)}scale={vn.TARGET_WIDTH}:{vn.TARGET_HEIGHT}:force_original_aspect_ratio="
          f"increase,crop={vn.TARGET_WIDTH}:{vn.TARGET_HEIGHT},fps={vn.FPS},setsar=1")
    if freeze > 0:
        vf += f",tpad=start_duration={freeze:.3f}:start_mode=clone"
    vf += f",tpad=stop_duration=5:stop_mode=clone,trim=duration={length:.3f}"
    _ff(["-ss", f"{start:.3f}", "-i", src, "-an", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
         "-pix_fmt", "yuv420p", out_mp4], "moment video")
    sr = vn.SAMPLE_RATE
    inputs = ["-ss", f"{start:.3f}", "-i", src]
    L = f"{length:.3f}"
    if game_audio:
        g = (f"[0:a]aformat=channel_layouts=stereo,aresample={sr},pan=mono|c0=0.5*c0+0.5*c1,"
             f"loudnorm=I=-16:TP=-2,aresample={sr},adelay={int(freeze * 1000)},"
             f"volume='if(lt(t,{duck_until:.3f}),{GAME_DUCK},1)':eval=frame,apad=whole_dur={L},atrim=0:{L}[g]")
    else:
        g = f"anullsrc=r={sr}:cl=mono,atrim=0:{L}[g]"
        inputs = []
    if narration_wav:
        n_idx = 1 if game_audio else 0
        inputs += ["-i", narration_wav]
        fc = (f"{g};[{n_idx}:a]aresample={sr},loudnorm=I=-15:TP=-2,aresample={sr},apad=whole_dur={L},atrim=0:{L}[n];"
              f"[g][n]amix=inputs=2:duration=first:normalize=0[a]")
    else:
        fc = f"{g};[g]anull[a]"
    _ff([*inputs, "-filter_complex", fc, "-map", "[a]", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", out_wav],
        "moment audio")


def punch_end(m: dict[str, Any]) -> float:
    """Clip time 1 s after the punchline's last word (the rest of the exchange is usually dead air)."""
    dur = float(m.get("dur") or 0.0)
    words = m.get("words") or []
    toks = [re.sub(r"[^a-z0-9]", "", w.lower()) for w in str(m.get("punchline") or "").split()]
    toks = [t_ for t_ in toks if t_]
    if not words or not toks:
        return dur
    norm = [re.sub(r"[^a-z0-9]", "", str(w.get("w", "")).lower()) for w in words]
    tail = toks[-3:]
    for i in range(len(norm) - len(tail), -1, -1):
        if norm[i:i + len(tail)] == tail:
            return min(dur, float(words[i + len(tail) - 1]["e"]) + 1.0)
    return dur


def punch_window(m: dict[str, Any]) -> tuple[float, float] | None:
    """Clip times (start, end) of the punchline words, or None when the harvest timings cannot find them."""
    words = m.get("words") or []
    toks = [re.sub(r"[^a-z0-9]", "", w.lower()) for w in str(m.get("punchline") or "").split()]
    toks = [t_ for t_ in toks if t_]
    if not words or not toks:
        return None
    norm = [re.sub(r"[^a-z0-9]", "", str(w.get("w", "")).lower()) for w in words]
    head = toks[:min(3, len(toks))]
    for i in range(len(norm) - len(head), -1, -1):
        if norm[i:i + len(head)] == head:
            end_i = min(len(words) - 1, i + len(toks) - 1)
            return float(words[i]["s"]), float(words[end_i]["e"])
    return None


def teaser_window(m: dict[str, Any], max_len: float) -> tuple[float, float] | None:
    """Cold-open window: the whole punchline if short enough, else its last line (" / "), else its last words.
    None when the punchline text there has a swear word the Whisper timings miss (it could not be bleeped)."""
    win = _teaser_window(m, max_len)
    if not win:
        return None
    timed = " ".join(str(w.get("w", "")) for w in m.get("words") or [] if win[0] - 0.3 <= float(w["s"]) <= win[1])
    if not _PROFANITY.search(timed):
        parts = [p_ for p_ in str(m.get("punchline") or "").split("/") if p_.strip()]
        text = str(m.get("punchline") or "") if punch_window(m) == win else (parts[-1] if parts else "")
        if _PROFANITY.search(text) and not _PROFANITY.search(" ".join(parts[:-1]) if punch_window(m) != win else ""):
            return None
    return win


def _teaser_window(m: dict[str, Any], max_len: float) -> tuple[float, float] | None:
    win = punch_window(m)
    if not win:
        return None
    if win[1] - win[0] <= max_len:
        return win
    words = [w for w in m.get("words") or [] if win[0] <= float(w["s"]) and float(w["e"]) <= win[1] + 0.01]
    parts = [p_ for p_ in str(m.get("punchline") or "").split("/") if p_.strip()]
    if len(parts) > 1:
        last = punch_window(dict(m, punchline=parts[-1]))
        if last and last[0] >= win[0] and last[1] - last[0] <= max_len:
            return last
    tail = []
    for w in reversed(words):  # last words up to max_len, on word boundaries
        if win[1] - float(w["s"]) > max_len:
            break
        tail.insert(0, w)
    if len(tail) >= 2:
        return float(tail[0]["s"]), win[1]
    return None


def bleep_profanity(wav: str, words: list[dict[str, Any]], offset: float) -> int:
    """Mute profane words in `wav` (word times - offset) and lay a 1 kHz beep over them; returns the count.
    Used for the cold-open teaser: strong profanity in the first seconds = limited ads after YPP."""
    spans = [(max(0.0, float(w["s"]) - offset - 0.03), float(w["e"]) - offset + 0.03)
             for w in words if _PROFANITY.search(str(w.get("w", "")))]
    spans = [(a, b) for a, b in spans if b > 0]
    if not spans:
        return 0
    cond = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in spans)
    tmp = wav + ".bleep.wav"
    sr = vn.SAMPLE_RATE
    fc = (f"[0:a]volume=enable='{cond}':volume=0[m];"
          f"aevalsrc='0.22*sin(2*PI*1000*t)*gt({cond},0)':s={sr}:d=10[b];"
          f"[m][b]amix=inputs=2:duration=first:normalize=0[a]")
    _ff(["-i", wav, "-filter_complex", fc, "-map", "[a]", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", tmp],
        "bleep")
    os.replace(tmp, wav)
    return len(spans)


def _concat_videos(parts: list[str], out: str, list_path: str) -> None:
    with open(list_path, "w", encoding="utf-8") as fh:
        for p in parts:
            fh.write(f"file '{p}'\n")
    _ff(["-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", out], "concat", timeout=600)


DEFAULT_MOMENT_SUB_CROP = 0.16  # story walkthroughs always have burned-in dialogue subtitles


def _measured_sub_crop(m: dict[str, Any]) -> float:
    """sub_crop of a moment. The detector sometimes misses the subtitles (moment_gi5sORTrvjI_5224: None, but
    "You're f***ing out!" visible in the Dec 10 test render), and every moment is spoken dialogue from a
    walkthrough with subtitles on -> fall back to the largest crop measured on the same source, else 0.16."""
    if m.get("sub_crop"):
        return float(m["sub_crop"])
    same = [float(v["sub_crop"]) for v in load_index().values()
            if v.get("source") == m.get("source") and v.get("sub_crop")]
    return max(same) if same else DEFAULT_MOMENT_SUB_CROP


MIN_MOMENT_SUB_CROP = 0.18  # the harvest measures ONE subtitle line; the game stacks a second one above it


def moment_sub_crop(m: dict[str, Any]) -> float:
    return max(_measured_sub_crop(m), MIN_MOMENT_SUB_CROP)


def _cta_clip(broll_dir: str) -> tuple[str, Any]:
    """Bright, sharp library clip under the like & subscribe outro."""
    from clip_index import load_index as load_broll_index, quality_score, usable
    idx = load_broll_index(broll_dir)
    good = [(quality_score(v), k, v) for k, v in idx.items()
            if usable(v) and os.path.isfile(os.path.join(broll_dir, k))]
    good.sort(key=lambda x: -x[0])
    _, name, info = random.choice(good[:20])
    return os.path.join(broll_dir, name), info.get("sub_crop") if info.get("has_subtitles") else None


def create_moments_video(broll_dir: str, temp_dir: str, history: list[dict] | None, voice: str = "Orion",
                         api_key: str | None = None) -> dict[str, Any]:
    from gemini_client import make_client
    pool = free_moments(history)
    if len(pool) < MIN_FREE_MOMENTS:
        raise MomentsUnavailable(f"Malo volnych momentu ({len(pool)})")
    pool.sort(key=lambda kv: (-int(kv[1].get("score") or 0), random.random()))
    cands = pool[:CANDIDATES]
    random.shuffle(cands)
    client = make_client(vn._load_api_key(api_key=api_key, broll_dir=broll_dir))

    best, best_rev, model_used, feedback = None, None, "", ""
    used_titles = [str(h.get("title")) for h in (history or []) if isinstance(h, dict) and h.get("title")]
    for attempt in range(3):
        data, model_used = write_script(client, cands, feedback, recent_titles=used_titles)
        rev = review(client, data, cands)
        why = stale_title(data.get("title", ""), used_titles)
        if why:
            rev = dict(rev, ok=False, score=min(int(rev.get("score") or 0), 6),
                       problems=list(rev.get("problems") or []) + [
                           f"Title repeats the channel ({why}): name the concrete situation instead."])
            print(f"   [Momenty] titulek '{data.get('title')}' se opakuje ({why}).", flush=True)
        if best_rev is None or rev["score"] > best_rev["score"] or (rev["ok"] and not best_rev["ok"]):
            best, best_rev = data, rev
        if rev["ok"]:
            break
        # The writer is stateless: without the rejected draft, "fix Moment 1's line" has nothing to refer to.
        draft = "\n".join(f"Moment/Line {n + 1} (id {k}): \"{ln}\"" for n, (k, ln) in
                          enumerate(zip(data["order"], data["lines"])))
        problems = "\n".join(f"- {p}" for p in rev["problems"]) or "- make it punchier"
        feedback = f"Rejected draft (title: \"{data.get('title', '')}\"):\n{draft}\nProblems:\n{problems}"
        print(f"   [Momenty] pokus {attempt + 1} neprosel - opravuji.", flush=True)
    data, rev = best, best_rev
    picked = [cands[k] for k in data["order"]]
    lines = data["lines"]

    run_id = f"mom_{int(time.time())}"
    os.makedirs(temp_dir, exist_ok=True)
    tts = vn.synthesize_script_audio(client, lines, temp_dir, run_id, voice)
    if not tts:
        tts = []
        for i, ln in enumerate(lines):
            wav = os.path.join(temp_dir, f"{run_id}_n{i}.wav")
            tts.append((wav, vn.synthesize_segment_audio(client, ln, wav + ".raw", wav, voice)))
    if vn.SPOKEN_CTA_OUTRO:
        cta_wav, cta_line, cta_dur = vn.get_cta_audio(client, temp_dir, run_id, voice, history)
    else:
        cta_line = vn.CTA_BADGE_LINE  # the last moment ends 1 s after its punchline and carries the badge

    parts_v, parts_a, segments, subs = [], [], [], []
    t = 0.0
    t_name, t_m = picked[-1]
    win = teaser_window(t_m, TEASER_MAX - 0.4) if COLD_OPEN else None
    if win:
        t_start = max(0.0, win[0] - 0.25)
        t_len = _frames(min(TEASER_MAX, win[1] + 0.45 - t_start))
        pv, pa = os.path.join(temp_dir, f"{run_id}_teaser.mp4"), os.path.join(temp_dir, f"{run_id}_teaser.wav")
        render_segment(os.path.join(MOMENTS_DIR, t_name), t_start, 0.0, t_len, moment_sub_crop(t_m), None, 0.0, pv, pa)
        n_bleep = bleep_profanity(pa, [w for w in t_m.get("words") or []
                                       if t_start <= float(w["s"]) < t_start + t_len], t_start)
        if n_bleep:
            print(f"   [Momenty] studeny start: {n_bleep}x vypipano", flush=True)
        parts_v.append(pv)
        parts_a.append(pa)
        segments.append({"index": 0, "clip_name": t_name, "duration": t_len, "start_time": 0.0, "end_time": t_len,
                         "visual_summary": "cold open: punchline teaser", "narration": "", "is_cta": False,
                         "teaser": True})
        timed = [{"start": float(w["s"]) - t_start, "end": float(w["e"]) - t_start,
                  "word": mask_profanity(w["w"].strip())}
                 for w in t_m.get("words") or [] if t_start <= float(w["s"]) < t_start + t_len - 0.1]
        if timed:
            subs.append({"start_time": timed[0]["start"], "end_time": t_len, "narration": "", "timed_words": timed})
        t = t_len
        print(f"   [Momenty] studeny start: pointa '{t_m.get('punchline')}' ({t_len:.1f} s)", flush=True)
    for i, ((name, m), line, (n_wav, n_dur)) in enumerate(zip(picked, lines, tts)):
        src = os.path.join(MOMENTS_DIR, name)
        lead = n_dur + GAP_AFTER_NARRATION
        speech_s = float(m.get("speech_s") or 0.0)
        start = max(0.0, speech_s - lead)
        freeze = _frames(max(0.0, lead - speech_s))
        length = _frames(freeze + punch_end(m) - start)
        pv, pa = os.path.join(temp_dir, f"{run_id}_m{i}.mp4"), os.path.join(temp_dir, f"{run_id}_m{i}.wav")
        render_segment(src, start, freeze, length, moment_sub_crop(m), n_wav, lead, pv, pa)
        parts_v.append(pv)
        parts_a.append(pa)
        game_t0 = t + freeze + (speech_s - start)
        segments.append({"index": len(segments), "clip_name": name, "duration": length, "start_time": t, "end_time": t + length,
                         "visual_summary": m.get("visual") or m.get("setup") or "", "narration": line,
                         "game_lines": m.get("lines") or [], "is_cta": False})
        subs.append({"start_time": t, "end_time": t + n_dur + 0.1, "narration": line})
        shift = t + freeze - start  # clip time -> video time
        pe = punch_end(m)
        timed = [{"start": float(w["s"]) + shift, "end": float(w["e"]) + shift, "word": mask_profanity(w["w"].strip())}
                 for w in m.get("words") or [] if start <= float(w["s"]) < pe - 0.9]  # pe = punchline end + 1 s
        if timed:
            subs.append({"start_time": timed[0]["start"], "end_time": t + length, "narration": "", "timed_words": timed})
        t += length

    if vn.SPOKEN_CTA_OUTRO:
        cta_src, cta_crop = _cta_clip(broll_dir)
        cta_len = _frames(cta_dur + 0.5)
        pv, pa = os.path.join(temp_dir, f"{run_id}_cta.mp4"), os.path.join(temp_dir, f"{run_id}_cta.wav")
        render_segment(cta_src, 0.3, 0.0, cta_len, cta_crop, cta_wav, 99.0, pv, pa, game_audio=False)
        parts_v.append(pv)
        parts_a.append(pa)
        segments.append({"index": len(segments), "clip_name": os.path.basename(cta_src), "duration": cta_len,
                         "start_time": t, "end_time": t + cta_len, "visual_summary": "CTA outro",
                         "narration": cta_line, "is_cta": True})
        subs.append({"start_time": t, "end_time": t + cta_len, "narration": cta_line})
        t += cta_len
    else:
        segments[-1]["cta_badge"] = True

    synced = os.path.join(temp_dir, f"{run_id}_synced.mp4")
    _concat_videos(parts_v, synced, os.path.join(temp_dir, f"{run_id}_list.txt"))
    audio = os.path.join(temp_dir, f"{run_id}_audio.wav")
    total = vn.concatenate_wav_segments(parts_a, audio)
    for p in parts_v + parts_a + [os.path.join(temp_dir, f"{run_id}_list.txt")] + [w for w, _ in tts]:
        try:
            os.remove(p)
        except OSError:
            pass
    if total > MAX_TOTAL + 3:
        print(f"   [Momenty] video ma {total:.1f} s (nad {MAX_TOTAL:.0f} s) - QA rozhodne.", flush=True)

    title = vn._clamp_title(vn.ensure_fresh_title(client, str(data.get("title") or "GTA 6 Characters Have No Filter"),
                                                  history, topic_hint="funny GTA 6 character reactions"))
    script = " ".join(lines)
    print(f"   [Momenty] '{title}' | {len(picked)} momenty | {total:.1f} s | skore {rev['score']}", flush=True)
    return {
        "title": title, "description": vn.clean_public_text(str(data.get("description") or "")),
        "category": "moments", "mode": "moments", "script": script,
        "used_clips": [n for n, _ in picked], "synced_video_path": synced, "audio_path": audio,
        "montage_raw_path": None, "cut_timestamps": [s["start_time"] for s in segments[1:]],
        "total_duration": total, "segments": segments, "subtitle_segments": subs, "model_used": model_used,
        "review": rev, "length_variant": "moments", "cta_line": cta_line,
        "hook_text": str(data.get("hook_text") or "")[:40], "hook_line": lines[0],
    }
