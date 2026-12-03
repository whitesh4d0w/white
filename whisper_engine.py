import difflib
import os
import re
from datetime import timedelta

# Fix pro PyAV >= 14.0 (odstranění nepodporovaného argumentu metadata_errors ve faster-whisper)
try:
    import av
    _orig_av_open = av.open
    def _safe_av_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return _orig_av_open(*args, **kwargs)
    av.open = _safe_av_open
except Exception:
    pass

from faster_whisper import WhisperModel
from config import (
    FONT_NAME, FONT_SIZE, PRIMARY_COLOR, SECONDARY_COLOR,
    OUTLINE_COLOR, OUTLINE_WIDTH, MARGIN_VERTICAL,
    TARGET_WIDTH, TARGET_HEIGHT
)

_model_cache = None

def get_whisper_model():
    global _model_cache
    if _model_cache is None:
        print("Loading Whisper model (base.en)...")
        _model_cache = WhisperModel("base.en", device="cpu", compute_type="int8")
    return _model_cache

def format_ass_time(sec: float) -> str:
    if sec < 0:
        sec = 0.0
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        s += 1
        cs = 0
    return f"{hours}:{minutes:02d}:{s:02d}.{cs:02d}"

def _norm_word(w: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (w or "").lower())


def align_script_words(script_segments: list, whisper_words: list) -> list:
    """
    Subtitle TEXT from the script, TIMING from Whisper. Each segment (start_time, end_time, narration) is aligned
    on its own: script words matched to Whisper words take their timestamps ("Vise City" never shows - the script
    says "Vice City"); the rest (numbers, names Whisper misheard) are spread over the gap by length.
    """
    out = []
    for seg in script_segments or []:
        if seg.get("timed_words"):  # already timed (game dialogue from the moments harvest): no Whisper guess
            out.extend({"start": float(w["start"]), "end": float(w["end"]), "word": str(w["word"]).upper()}
                       for w in seg["timed_words"] if _norm_word(str(w.get("word", ""))))
            continue
        try:
            s0, s1 = float(seg["start_time"]), float(seg["end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        text = str(seg.get("narration", "")).replace("{", "").replace("}", "").replace("\\", "")
        toks = [t for t in text.split() if _norm_word(t)]
        if not toks:
            continue
        ww = [w for w in whisper_words if s0 - 0.08 <= (w["start"] + w["end"]) / 2.0 < s1 + 0.08]
        times = [None] * len(toks)
        sm = difflib.SequenceMatcher(a=[_norm_word(t) for t in toks], b=[_norm_word(w["word"]) for w in ww],
                                     autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
                for k in range(i2 - i1):  # same word, or a misheard one in the same slot ("Vise" for "Vice")
                    times[i1 + k] = (ww[j1 + k]["start"], ww[j1 + k]["end"])
        speech_start = max(s0, ww[0]["start"]) if ww else s0
        speech_end = min(s1, ww[-1]["end"]) if ww else max(s0 + 0.2, s1 - 0.05)
        i = 0
        while i < len(toks):
            if times[i] is not None:
                i += 1
                continue
            j = i
            while j < len(toks) and times[j] is None:
                j += 1
            left = times[i - 1][1] if i > 0 else speech_start
            right = times[j][0] if j < len(toks) else speech_end
            if right - left < 0.12 * (j - i):
                right = left + 0.12 * (j - i)
            # digits are spoken much longer than they are written ("3" = "three", "50" = "fifty")
            lens = [max(1, len(_norm_word(t))) * (4 if _norm_word(t).isdigit() else 1) for t in toks[i:j]]
            total, cur = float(sum(lens)), left
            for k, ln in enumerate(lens):
                nxt = cur + (right - left) * ln / total
                times[i + k] = (cur, nxt)
                cur = nxt
            i = j
        for t, (a, b) in zip(toks, times):
            out.append({"start": float(a), "end": float(max(b, a + 0.05)), "word": t.upper()})
    return out


def transcribe_and_make_subtitles(
    audio_path: str,
    ass_path: str,
    max_words_per_chunk: int = 3,
    header_title: str = "{\\c&H0000F5FF&}GTA 6{\\c&H00FFFFFF&} | SECRET DETAILS",
    hook_text: str = "",
    show_cta: bool = True,
    script_segments: list = None,
) -> float:
    """
    Transcribes audio using faster-whisper and generates TOP-TIER kinetic karaoke ASS subtitles.
    - 2-3 words per phrase for ultra-fast retention pacing
    - Active spoken word highlighted in bright neon yellow (&H0000F5FF&) with 112% pop scale
    - Thick 7px black outline and deep drop shadow for 100% legibility on any background
    - Top context badge anchored at top of screen
    - Ending CTA badge for subscription retention
    """
    model = get_whisper_model()
    segments, info = model.transcribe(audio_path, word_timestamps=True, language="en")

    words_list = []
    for segment in segments:
        if segment.words:
            for w in segment.words:
                clean_w = w.word.strip().upper()
                if clean_w:
                    words_list.append({
                        "start": float(w.start),
                        "end": float(w.end),
                        "word": clean_w
                    })

    if script_segments:
        aligned = align_script_words(script_segments, words_list)
        if aligned:
            words_list = aligned

    # Header style, Default (karaoke text), and CTA style
    ass_header = f"""[Script Info]
Title: GTA 6 Shorts Dynamic Kinetic Subtitles
ScriptType: v4.00+
PlayResX: {TARGET_WIDTH}
PlayResY: {TARGET_HEIGHT}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{FONT_NAME},72,&H00FFFFFF,&H000000FF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,7,3,2,40,40,680,1
Style: Header,{FONT_NAME},42,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,5,3,8,40,40,130,1
Style: Hook,{FONT_NAME},118,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,9,4,5,60,60,0,1
Style: CTA,{FONT_NAME},52,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,6,3,2,40,40,470,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dialogue_lines = []
    total_duration = float(info.duration)

    # 1. Top Context Badge (shown during opening hook, fades out cleanly after 3.5s)
    if header_title:
        h_end = format_ass_time(min(3.5, total_duration + 0.2))
        dialogue_lines.append(
            f"Dialogue: 2,0:00:00.00,{h_end},Header,,0,0,0,,{{\\fad(250,400)}}{header_title}"
        )

    # 1b. Big scroll-stopping hook text for the first ~1.8s (centre of the frame, pop-in)
    if hook_text:
        hook_clean = hook_text.replace("{", "").replace("}", "").replace("\\", "").strip().upper()
        if hook_clean:
            hook_end = format_ass_time(min(1.8, max(0.8, total_duration)))
            dialogue_lines.append(
                f"Dialogue: 3,0:00:00.00,{hook_end},Hook,,0,0,0,,"
                f"{{\\fscx70\\fscy70\\t(0,120,\\fscx108\\fscy108)\\t(120,220,\\fscx100\\fscy100)\\fad(0,150)}}"
                f"{{\\c&H0000F5FF&}}{hook_clean}"
            )

    # 2. Chunk words cleanly by punctuation, natural speech pauses (>= 0.25s), and max length
    chunks = []
    current_chk = []
    for idx, w_item in enumerate(words_list):
        current_chk.append(w_item)
        ends_clause = w_item["word"].endswith((".", "!", "?", ",", ";", ":"))
        has_pause = (
            idx + 1 < len(words_list)
            and (words_list[idx + 1]["start"] - w_item["end"]) >= 0.25
        )
        if len(current_chk) >= max_words_per_chunk or ends_clause or has_pause:
            chunks.append(current_chk)
            current_chk = []
    if current_chk:
        chunks.append(current_chk)

    # 3. Generate active word highlights
    last_end = 0.0
    for c_idx, chk in enumerate(chunks):
        for w_idx, w in enumerate(chk):
            w_start = max(last_end, w["start"])

            # Calculate word end
            if w_idx < len(chk) - 1:
                next_w = chk[w_idx + 1]
                w_end = max(w_start + 0.12, next_w["start"])
            else:
                if c_idx < len(chunks) - 1:
                    next_chk_start = chunks[c_idx + 1][0]["start"]
                    if next_chk_start > w_start and (next_chk_start - w["end"]) < 0.28:
                        w_end = next_chk_start
                    else:
                        w_end = max(w_start + 0.18, w["end"])
                else:
                    w_end = max(w_start + 0.25, w["end"])

            last_end = w_end
            st_str = format_ass_time(w_start)
            et_str = format_ass_time(w_end)

            # Build line: active word has neon yellow + pop scale
            parts = []
            for j, ow in enumerate(chk):
                txt = ow["word"]
                if j == w_idx:
                    parts.append(f"{{\\c&H0000F5FF&\\fscx112\\fscy112}}{txt}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    parts.append(txt)

            line_text = " ".join(parts)
            dialogue_lines.append(f"Dialogue: 0,{st_str},{et_str},Default,,0,0,0,,{line_text}")

    # 4. Closing CTA badge on last 3.2 seconds
    if show_cta and total_duration > 3.0:
        cta_start = max(0.0, total_duration - 3.2)
        cta_end = total_duration + 0.3
        start_str = format_ass_time(cta_start)
        end_str = format_ass_time(cta_end)
        cta_line = f"Dialogue: 1,{start_str},{end_str},CTA,,0,0,0,,{{\\fad(250,200)}}{{\\c&H0000F5FF&}}LIKE & SUBSCRIBE{{\\c&H00FFFFFF&}} | DAILY GTA 6"
        dialogue_lines.append(cta_line)

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_header + "\n".join(dialogue_lines) + "\n")

    return total_duration
