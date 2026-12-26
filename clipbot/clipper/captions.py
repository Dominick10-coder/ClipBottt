"""Word-pop captions as an ASS subtitle file (burned in by ffmpeg/libass).

Style: 2-3 big bold UPPERCASE words at a time, white with a thick black outline, the word being spoken
highlighted in gold. Optional hook text in a white box at the top for the first few seconds.
"""
from __future__ import annotations

import re

from clipbot.clipper.layout import OUT_H, OUT_W

GOLD = "&H003DC8FF"     # ASS colours are &HAABBGGRR -> #FFC83D
WHITE = "&H00FFFFFF"
BLACK = "&H00000000"


def words_in_range(words: list[dict], segment_start: float, start: float, end: float) -> list[dict]:
    """Words (times relative to the transcribed segment) -> clip-relative times within [start, end]
    (both in VOD seconds)."""
    out = []
    for w in words or []:
        a = segment_start + float(w["start"]) - start
        b = segment_start + float(w["end"]) - start
        if b <= 0 or a >= end - start:
            continue
        text = str(w.get("word", "")).strip()
        if text:
            out.append({"start": max(0.0, a), "end": min(end - start, max(b, a + 0.08)), "word": text})
    return out


def realign(words: list[dict], edited_text: str) -> list[dict]:
    """Apply your caption edits. Same number of words -> keep each word's timing. Different count ->
    spread the new words across the same time span, weighted by word length."""
    tokens = edited_text.split()
    if not tokens or not words:
        return []
    if len(tokens) == len(words):
        return [{**w, "word": t} for w, t in zip(words, tokens)]
    t0, t1 = words[0]["start"], words[-1]["end"]
    weights = [len(t) + 2 for t in tokens]
    total, acc, out = sum(weights), 0.0, []
    for t, wt in zip(tokens, weights):
        a = t0 + (t1 - t0) * acc / total
        acc += wt
        out.append({"start": round(a, 3), "end": round(t0 + (t1 - t0) * acc / total, 3), "word": t})
    return out


def group_words(words: list[dict], max_words: int = 3, max_chars: int = 16, max_gap: float = 0.7) -> list[list[dict]]:
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        if cur and (len(cur) >= max_words or w["start"] - cur[-1]["end"] > max_gap
                    or sum(len(x["word"]) + 1 for x in cur) + len(w["word"]) > max_chars):
            groups.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[.!?]$", w["word"]):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _clean(word: str) -> str:
    return ass_escape(word).upper()


def build_ass(words: list[dict], duration: float, caption_y: int, hook: str | None = None,
              hook_seconds: float = 4.0, font: str = "Arial Black", hook_y: int | None = None) -> str:
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {OUT_W}
PlayResY: {OUT_H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},86,{WHITE},{WHITE},{BLACK},&H64000000,-1,0,0,0,100,100,1,0,1,7,3,5,60,60,0,1
Style: Hook,{font},58,{BLACK},{BLACK},{WHITE},{WHITE},-1,0,0,0,100,100,0,0,3,18,0,8,70,70,120,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    if hook and hook.strip():
        end = duration if hook_seconds <= 0 else min(duration, hook_seconds)
        pos = f"\\an5\\pos({OUT_W // 2},{hook_y})" if hook_y else ""
        lines.append(f"Dialogue: 1,{ass_time(0)},{ass_time(end)},Hook,,0,0,0,,"
                     f"{{{pos}\\fad(150,250)}}{ass_escape(hook.strip())}")
    groups = group_words(words)
    for gi, g in enumerate(groups):
        g_end = g[-1]["end"]
        if gi + 1 < len(groups) and groups[gi + 1][0]["start"] - g_end < 0.35:
            g_end = groups[gi + 1][0]["start"]          # no flicker between close groups
        for wi, w in enumerate(g):
            a = w["start"] if wi else g[0]["start"]
            b = g[wi + 1]["start"] if wi + 1 < len(g) else g_end
            if b - a < 0.05:
                continue
            parts = [f"{{\\c{GOLD}}}{_clean(x['word'])}{{\\c{WHITE}}}" if i == wi else _clean(x["word"])
                     for i, x in enumerate(g)]
            pop = "{\\fscx112\\fscy112\\t(0,90,\\fscx100\\fscy100)}" if wi == 0 else ""
            lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(min(b, duration))},Caption,,0,0,0,,"
                         f"{{\\pos({OUT_W // 2},{caption_y})}}{pop}{' '.join(parts)}")
    return head + "\n".join(lines) + "\n"
