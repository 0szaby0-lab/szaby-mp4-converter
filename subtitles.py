#!/usr/bin/env python3
"""Lyrics alignment parsing (Suno aligned_lyrics, LRC, SRT, plain text) and ASS subtitle generation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Matches [tag] or **[tag]** or *[tag]* or __[tag]__
BRACKET_LINE_RE = re.compile(r"^\s*(?:[*_]{1,3}\s*)?\[([^\]]+)\](?:\s*[*_]{1,3})?\s*$")
MARKDOWN_BOLD_BRACKET_RE = re.compile(r"^\s*[*_]{1,3}\s*\[[^\]]+\]\s*[*_]{1,3}\s*$")
STRUCTURAL_KEYWORD_RE = re.compile(
    r"\b("
    r"intro|outro|verse|chorus|pre-chorus|post-chorus|pre|post|final|hook|bridge|refrain|"
    r"interlude|instrumental|break|solo|drop|build|buildup|fade|end|ending|coda|vamp|tag|"
    r"spoken|whisper|whispered|narration|narrator|rap|rapping|chant|choir|chorale|gospel|"
    r"vocal|vocals|voice|duet|harmony|harmonies|ad-lib|adlib|scream|laugh|gasp|sigh|breath|"
    r"pause|silence|part|section|stanza|beat|bass|drum|drums|percussion|riff|melody|tempo|"
    r"crescendo|diminuendo|soft|softly|loud|loudly|slow|slowly|fast|acappella|a capella|"
    r"bevezető|bevezeto|versszak|refrén|refren|előjáték|elojatek|közjáték|kozjatek|"
    r"instrumentális|instrumentalis|szóló|szolo|finálé|finale|vége|vege|rész|resz|szakasz|"
    r"beszélve|beszelve|nevetve|suttogva|ének|enek|női|noi|férfi|ferfi|kórus|korus|"
    r"halkan|hangosan|dob|basszus|szünet|szunet|taps|fütty|futty"
    r")\b",
    re.IGNORECASE,
)
INSTRUMENTAL_KEYWORD_RE = re.compile(
    r"\b("
    r"instrumental|interlude|break|solo|sax|saxophone|violin|guitar|piano|synth|organ|flute|"
    r"trumpet|cello|strings|brass|drop|drum|drums|percussion|"
    r"instrumentális|instrumentalis|közjáték|kozjatek|szóló|szolo|szaxofon|hegedű|hegedu|"
    r"gitár|gitar|zongora|dob|szintetizátor|szintetizator"
    r")\b",
    re.IGNORECASE,
)

LRC_LINE_RE = re.compile(r"^((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+)(.*)$")
LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
LRC_WORD_TS_RE = re.compile(r"<(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?>([^<]*)")
SRT_TS_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


@dataclass
class WordTiming:
    text: str
    start_s: float
    end_s: float


@dataclass
class SubtitleLine:
    start_s: float
    end_s: float
    words: list[WordTiming]

    @property
    def plain_text(self) -> str:
        return " ".join(w.text for w in self.words).strip()


def classify_bracket_line(raw_line: str) -> tuple[str, str]:
    """Classify a bracketed line.

    Returns (kind, cleaned_text):
    - ('instrumental', '') for instrumental/solo break headers
    - ('header', '') for non-sung verse/chorus/stage direction headers
    - ('lyric', inner_text) for sung ad-libs like [Hajrááá! Ihaj! Csuhajja!]
    - ('text', raw_line) if not a bracketed line
    """
    stripped = raw_line.strip()
    if not stripped:
        return ("blank", "")

    m = BRACKET_LINE_RE.match(stripped)
    if not m:
        return ("text", stripped)

    inner = m.group(1).strip()
    is_markdown_wrapped = bool(MARKDOWN_BOLD_BRACKET_RE.match(stripped))

    if INSTRUMENTAL_KEYWORD_RE.search(inner):
        return ("instrumental", "")

    if is_markdown_wrapped or STRUCTURAL_KEYWORD_RE.search(inner):
        return ("header", "")

    # Style / direction separators inside brackets (e.g. "1. rész – vidáman", "Bridge: softly")
    if any(sep in inner for sep in ("–", "—", ":", ",", "|", "/")):
        return ("header", "")

    # Block generic Suno metatags like [Pre-Hook], [Repeat], [Melodic] unless clearly a sung exclamation
    if "!" not in inner and "?" not in inner:
        return ("header", "")

    # Sung ad-lib / shout inside brackets (e.g. "[Hajrááá! Ihaj! Csuhajja!]")
    return ("lyric", inner)


INLINE_BRACKET_RE = re.compile(r"(?:[*_]{1,3}\s*)?\[([^\]]+)\](?:\s*[*_]{1,3})?")


def _strip_inline_bracket_tags(text: str) -> str:
    """Remove Suno [tag] headers inside a line while unwrapping sung [shout!] brackets."""

    def _repl(match: re.Match[str]) -> str:
        kind, cleaned = classify_bracket_line(match.group(0))
        if kind == "lyric" and cleaned:
            return cleaned
        return ""

    cleaned_line = INLINE_BRACKET_RE.sub(_repl, text)
    return re.sub(r"\s+", " ", cleaned_line).strip()


def clean_lyrics_text(raw_text: str) -> str:
    """Strip Suno markdown/section headers while keeping sung lines and blank stanza breaks."""
    out: list[str] = []
    for raw in raw_text.splitlines():
        kind, text = classify_bracket_line(raw)
        if kind == "blank":
            if out and out[-1] != "":
                out.append("")
        elif kind in ("header", "instrumental"):
            if out and out[-1] != "":
                out.append("")
        else:
            cleaned = _strip_inline_bracket_tags(text)
            if cleaned:
                out.append(cleaned)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def _parse_mmss(minutes: str, seconds: str, frac: str | None) -> float:
    m = int(minutes)
    s = int(seconds)
    if not frac:
        return m * 60.0 + s
    if len(frac) == 1:
        ms = int(frac) / 10.0
    elif len(frac) == 2:
        ms = int(frac) / 100.0
    else:
        ms = int(frac[:3]) / 1000.0
    return m * 60.0 + s + ms


def _parse_hms_ms(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600.0 + int(m) * 60.0 + int(s) + int(ms) / 1000.0


def _clean_word_text(raw: str) -> str:
    return re.sub(r"\s+", " ", raw).strip()


def _distribute_words_in_span(text: str, start_s: float, end_s: float) -> list[WordTiming]:
    tokens = [t for t in re.split(r"\s+", text.strip()) if t]
    if not tokens:
        return []
    span = max(0.3, end_s - start_s)
    sing_span = min(span, max(min(span, 0.75), min(span * 0.68, len(text) * 0.068)))
    sing_end = start_s + sing_span
    weights = [max(1, len(t)) for t in tokens]
    total_weight = sum(weights)
    out: list[WordTiming] = []
    cursor = start_s
    for idx, tok in enumerate(tokens):
        dur = sing_span * (weights[idx] / total_weight)
        w_end = sing_end if idx == len(tokens) - 1 else min(sing_end, cursor + dur)
        out.append(WordTiming(text=tok, start_s=cursor, end_s=max(cursor + 0.08, w_end)))
        cursor = w_end
    return out


def shift_lines(lines: list[SubtitleLine], offset_s: float) -> list[SubtitleLine]:
    if not offset_s:
        return lines
    shifted: list[SubtitleLine] = []
    for ln in lines:
        new_start = max(0.0, ln.start_s + offset_s)
        new_end = max(new_start + 0.25, ln.end_s + offset_s)
        new_words = [
            WordTiming(
                text=w.text,
                start_s=max(0.0, w.start_s + offset_s),
                end_s=max(0.08, w.end_s + offset_s),
            )
            for w in ln.words
        ]
        shifted.append(SubtitleLine(start_s=new_start, end_s=new_end, words=new_words))
    return shifted


def group_aligned_words(raw_words: list[dict[str, Any]]) -> list[SubtitleLine]:
    """Group Suno word-level alignment entries into readable subtitle lines, dropping stage headers."""
    lines: list[SubtitleLine] = []
    current_words: list[WordTiming] = []
    current_chars = 0
    in_bracket = False
    bracket_buf: list[str] = []

    def flush_line() -> None:
        nonlocal current_words, current_chars
        if not current_words:
            return
        joined = " ".join(w.text for w in current_words).strip()
        kind, cleaned_text = classify_bracket_line(joined)
        if kind in ("header", "instrumental", "blank"):
            current_words = []
            current_chars = 0
            return

        if kind == "lyric" and len(current_words) == 1:
            current_words[0].text = cleaned_text

        filtered: list[WordTiming] = []
        for w in current_words:
            w_kind, w_clean = classify_bracket_line(w.text)
            if w_kind in ("header", "instrumental", "blank"):
                continue
            if w_kind == "lyric":
                w.text = w_clean
            else:
                w.text = _strip_inline_bracket_tags(w.text)
                if not w.text:
                    continue
            filtered.append(w)

        if filtered:
            joined = " ".join(w.text for w in filtered).strip()
            if (
                joined
                and not re.search(r"[áéíóöőúüűÁÉÍÓÖŐÚÜŰ]", joined)
                and re.search(
                    r"\b(melodic|vocals|emotional|r'n'b|rnb|hip-hop|hiphop|heavy bass|synth|mid-tempo|beat|flow|guitar intro)\b",
                    joined,
                    re.IGNORECASE,
                )
            ):
                pass
            else:
                lines.append(
                    SubtitleLine(
                        start_s=filtered[0].start_s,
                        end_s=max(filtered[0].start_s + 0.25, filtered[-1].end_s),
                        words=filtered,
                    )
                )
        current_words = []
        current_chars = 0

    def push_word(text_val: str, w_start: float, w_end: float) -> None:
        nonlocal current_chars, in_bracket
        txt = _clean_word_text(text_val)
        if not txt:
            return
        # Handle bracketed spans split across multiple tokens (e.g. "[Pre-" + "Chorus]")
        if in_bracket:
            if "]" in txt:
                before, after = txt.split("]", 1)
                bracket_buf.append(before)
                full_tag = "[" + " ".join(p for p in bracket_buf if p).strip() + "]"
                bracket_buf.clear()
                in_bracket = False
                b_kind, b_clean = classify_bracket_line(full_tag)
                if b_kind == "lyric" and b_clean:
                    for tok in b_clean.split():
                        current_words.append(WordTiming(text=tok, start_s=w_start, end_s=w_end))
                        current_chars += len(tok) + 1
                if after.strip():
                    push_word(after, w_start, w_end)
            else:
                bracket_buf.append(txt)
            return

        if "[" in txt:
            txt = _strip_inline_bracket_tags(txt)
            if "[" in txt and "]" not in txt:
                prefix, rest = txt.split("[", 1)
                if prefix.strip():
                    push_word(prefix, w_start, w_end)
                in_bracket = True
                bracket_buf.clear()
                if rest.strip():
                    bracket_buf.append(rest.strip())
                return
            if not txt:
                return

        if txt.startswith("-") and current_words:
            prev = current_words[-1]
            prev.text = prev.text + txt
            prev.end_s = max(prev.end_s, w_end)
            current_chars += len(txt)
            return

        if current_words:
            gap = w_start - current_words[-1].end_s
            if gap > 1.1 or len(current_words) >= 8 or (current_chars + len(txt) > 42):
                flush_line()

        current_words.append(WordTiming(text=txt, start_s=w_start, end_s=w_end))
        current_chars += len(txt) + 1

    for item in raw_words:
        if not isinstance(item, dict):
            continue
        raw_text = str(item.get("word") or "")
        if not raw_text:
            continue
        try:
            start_s = max(0.0, float(item.get("start_s", 0.0)))
            end_s = max(start_s + 0.08, float(item.get("end_s", start_s + 0.2)))
        except (TypeError, ValueError):
            continue

        has_newline = "\n" in raw_text
        parts = [p.strip() for p in raw_text.splitlines() if p.strip()]
        if not parts:
            if has_newline:
                flush_line()
            continue

        if len(parts) > 1:
            for idx, part in enumerate(parts):
                sub_start = start_s + (end_s - start_s) * (idx / len(parts))
                sub_end = start_s + (end_s - start_s) * ((idx + 1) / len(parts))
                push_word(part, sub_start, sub_end)
                if idx < len(parts) - 1:
                    flush_line()
            if raw_text.endswith("\n"):
                flush_line()
            continue

        push_word(parts[0], start_s, end_s)
        if has_newline:
            flush_line()

    flush_line()
    return lines


def parse_lrc(text: str, total_duration: float | None = None) -> list[SubtitleLine]:
    entries: list[tuple[float, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = LRC_LINE_RE.match(line)
        if not m:
            continue
        ts_block, body = m.group(1), m.group(2).strip()
        if not body:
            continue
        plain_body = re.sub(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>", "", body).strip()
        kind, _ = classify_bracket_line(plain_body)
        if kind in ("header", "instrumental", "blank"):
            continue
        if not LRC_WORD_TS_RE.search(body):
            body = _strip_inline_bracket_tags(plain_body)
            if not body:
                continue
        for tm in LRC_TS_RE.finditer(ts_block):
            t_s = _parse_mmss(tm.group(1), tm.group(2), tm.group(3))
            entries.append((t_s, body))

    entries.sort(key=lambda item: item[0])
    if not entries:
        return []

    lines: list[SubtitleLine] = []
    for idx, (start_s, body) in enumerate(entries):
        next_start = entries[idx + 1][0] if idx + 1 < len(entries) else None
        if next_start is not None:
            end_s = max(start_s + 0.35, min(next_start - 0.05, start_s + 8.0))
        elif total_duration and total_duration > start_s + 0.4:
            end_s = min(total_duration, start_s + 6.0)
        else:
            end_s = start_s + 4.0

        word_matches = list(LRC_WORD_TS_RE.finditer(body))
        if word_matches:
            words: list[WordTiming] = []
            for w_idx, wm in enumerate(word_matches):
                w_text = _clean_word_text(wm.group(4))
                if not w_text:
                    continue
                w_kind, w_clean = classify_bracket_line(w_text)
                if w_kind in ("header", "instrumental", "blank"):
                    continue
                w_text = w_clean if w_kind == "lyric" else _strip_inline_bracket_tags(w_text)
                if not w_text:
                    continue
                w_start = _parse_mmss(wm.group(1), wm.group(2), wm.group(3))
                w_next = (
                    _parse_mmss(
                        word_matches[w_idx + 1].group(1),
                        word_matches[w_idx + 1].group(2),
                        word_matches[w_idx + 1].group(3),
                    )
                    if w_idx + 1 < len(word_matches)
                    else end_s
                )
                words.append(WordTiming(text=w_text, start_s=w_start, end_s=max(w_start + 0.08, w_next)))
            if words:
                lines.append(SubtitleLine(start_s=words[0].start_s, end_s=max(end_s, words[-1].end_s), words=words))
                continue

        words = _distribute_words_in_span(body, start_s, end_s)
        if words:
            lines.append(SubtitleLine(start_s=start_s, end_s=end_s, words=words))

    return lines


def parse_srt(text: str) -> list[SubtitleLine]:
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
    lines: list[SubtitleLine] = []
    for block in blocks:
        raw_lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(raw_lines) < 2:
            continue
        ts_idx = 0 if SRT_TS_RE.search(raw_lines[0]) else 1
        if ts_idx >= len(raw_lines):
            continue
        m = SRT_TS_RE.search(raw_lines[ts_idx])
        if not m:
            continue
        start_s = _parse_hms_ms(m.group(1), m.group(2), m.group(3), m.group(4))
        end_s = max(
            start_s + 0.25,
            _parse_hms_ms(m.group(5), m.group(6), m.group(7), m.group(8)),
        )
        body = " ".join(raw_lines[ts_idx + 1 :]).strip()
        body = re.sub(r"<[^>]+>", "", body)
        kind, cleaned = classify_bracket_line(body)
        if kind in ("header", "instrumental", "blank") or not cleaned:
            continue
        cleaned = _strip_inline_bracket_tags(cleaned)
        if not cleaned:
            continue
        words = _distribute_words_in_span(cleaned, start_s, end_s)
        if words:
            lines.append(SubtitleLine(start_s=start_s, end_s=end_s, words=words))
    return lines


def distribute_plain_lyrics(
    text: str,
    total_duration: float | None = None,
    *,
    active_start_s: float | None = None,
    active_end_s: float | None = None,
) -> list[SubtitleLine]:
    """Distribute plain lyrics across active audio span, stripping headers and reserving instrumental breaks."""
    items: list[tuple[str, str]] = []  # ("lyric", line) | ("gap", "") | ("instrumental", "")
    for raw in text.splitlines():
        kind, cleaned = classify_bracket_line(raw)
        if kind == "blank":
            if items and items[-1][0] == "lyric":
                items.append(("gap", ""))
        elif kind == "instrumental":
            if items and items[-1][0] != "instrumental":
                items.append(("instrumental", ""))
        elif kind == "header":
            if items and items[-1][0] == "lyric":
                items.append(("gap", ""))
        elif cleaned:
            stripped = _strip_inline_bracket_tags(cleaned)
            if stripped:
                items.append(("lyric", stripped))

    while items and items[0][0] != "lyric":
        items.pop(0)
    while items and items[-1][0] != "lyric":
        items.pop()

    lyric_count = sum(1 for k, _ in items if k == "lyric")
    if lyric_count == 0:
        return []

    dur = float(total_duration) if total_duration and total_duration > 4.0 else max(12.0, lyric_count * 3.5)
    start_pad = (
        max(0.4, min(22.0, active_start_s))
        if active_start_s is not None and active_start_s > 0.2
        else min(2.2, dur * 0.018)
    )
    end_limit = (
        min(dur, active_end_s)
        if active_end_s is not None and active_end_s > start_pad + 3.0
        else dur - min(15.0, dur * 0.085)
    )
    usable = max(4.0, end_limit - start_pad)

    # Keep stanza gaps compact so verses don't drift behind the singing
    weights: list[float] = []
    for kind, content in items:
        if kind == "lyric":
            weights.append(float(max(12, len(content) + 6)))
        elif kind == "gap":
            weights.append(3.0)
        else:  # instrumental solo break
            weights.append(65.0)
    total_w = sum(weights)

    lines: list[SubtitleLine] = []
    cursor = start_pad
    for idx, (kind, content) in enumerate(items):
        span = usable * (weights[idx] / total_w)
        if kind == "lyric":
            line_end = cursor + max(0.55, span - 0.08)
            words = _distribute_words_in_span(content, cursor, line_end)
            if words:
                lines.append(SubtitleLine(start_s=cursor, end_s=line_end, words=words))
        cursor += span
    return lines


def parse_lyrics_input(
    text: str,
    total_duration: float | None = None,
    *,
    active_start_s: float | None = None,
    active_end_s: float | None = None,
    offset_s: float = 0.0,
) -> list[SubtitleLine]:
    raw = text.strip()
    if not raw:
        return []
    lines: list[SubtitleLine] = []
    if SRT_TS_RE.search(raw):
        lines = parse_srt(raw)
    if not lines and (LRC_LINE_RE.search(raw) or any(LRC_LINE_RE.match(ln.strip()) for ln in raw.splitlines())):
        lines = parse_lrc(raw, total_duration=total_duration)
    if not lines:
        lines = distribute_plain_lyrics(
            raw,
            total_duration=total_duration,
            active_start_s=active_start_s,
            active_end_s=active_end_s,
        )
    return shift_lines(lines, offset_s)


def lines_to_lrc(lines: list[SubtitleLine]) -> str:
    """Convert SubtitleLines into enhanced LRC with word timestamps for preview/editing."""
    out: list[str] = []
    for ln in lines:
        if not ln.words:
            continue
        m = int(ln.start_s // 60)
        s = int(ln.start_s % 60)
        cs = int(round((ln.start_s % 1) * 100)) % 100
        word_chunks: list[str] = []
        for w in ln.words:
            wm = int(w.start_s // 60)
            ws = int(w.start_s % 60)
            wcs = int(round((w.start_s % 1) * 100)) % 100
            word_chunks.append(f"<{wm:02d}:{ws:02d}.{wcs:02d}>{w.text}")
        out.append(f"[{m:02d}:{s:02d}.{cs:02d}] " + " ".join(word_chunks))
    return "\n".join(out)


def _format_ass_time(seconds: float) -> str:
    total_cs = max(0, int(round(seconds * 100)))
    h = total_cs // 360000
    rem = total_cs % 360000
    m = rem // 6000
    rem = rem % 6000
    s = rem // 100
    cs = rem % 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")


SUBTITLE_STYLE_THEMES: dict[str, dict[str, Any]] = {
    "classic": {
        "primary": "&H00FFFFFF",
        "secondary_karaoke": "&H65FFFFFF",
        "base": "&H00FFFFFF",
        "active": "&H00FFD400",
        "outline": "&H80000000",
        "back": "&H60000000",
        "next_color": "&H70CBD5E1",
        "border": 2.5,
    },
    "christmas_gold": {
        "primary": "&H0047E0FD",
        "secondary_karaoke": "&H50EBFFFE",
        "base": "&H00EBFFFE",
        "active": "&H0047E0FD",
        "outline": "&H201D1D7F",
        "back": "&H700A0A45",
        "next_color": "&H80A6E6FD",
        "border": 3.2,
    },
    "christmas_candy": {
        "primary": "&H004444EF",
        "secondary_karaoke": "&H40FFFFFF",
        "base": "&H00FFFFFF",
        "active": "&H004444EF",
        "outline": "&H2016450B",
        "back": "&H7010230F",
        "next_color": "&H80BBF7D0",
        "border": 3.2,
    },
    "christmas_ice": {
        "primary": "&H00F8BD38",
        "secondary_karaoke": "&H45FFF9F0",
        "base": "&H00FFF9F0",
        "active": "&H00F8BD38",
        "outline": "&H206E4A0C",
        "back": "&H702D1907",
        "next_color": "&H80FDE6BA",
        "border": 3.2,
    },
    "christmas_pine": {
        "primary": "&H0080DE4A",
        "secondary_karaoke": "&H45C3F9FE",
        "base": "&H00C3F9FE",
        "active": "&H0080DE4A",
        "outline": "&H20162E05",
        "back": "&H70182806",
        "next_color": "&H80A6E6FD",
        "border": 3.2,
    },
    "christmas_neon": {
        "primary": "&H0047E0FD",
        "secondary_karaoke": "&H55FFFFFF",
        "base": "&H00FFFFFF",
        "active": "&H0047E0FD",
        "active_cycle": ("&H0047E0FD", "&H008571FB", "&H0080DE4A", "&H00FCBD38"),
        "outline": "&H20080808",
        "back": "&H75140A08",
        "next_color": "&H80E2E8F0",
        "border": 3.4,
    },
}


def build_ass_subtitles(
    lines: list[SubtitleLine],
    *,
    mode: str = "karaoke",
    subtitle_style: str = "classic",
    width: int = 1080,
    height: int = 1080,
    title: str = "",
    title_color: str = "&H00FFFFFF",
    title_outline_color: str = "&HB0000000",
) -> str:
    """Generate an ASS subtitle script in 'line', 'karaoke', or 'typewriter' mode."""
    theme = SUBTITLE_STYLE_THEMES.get(subtitle_style, SUBTITLE_STYLE_THEMES["classic"])
    min_dim = min(width, height)
    font_size = max(34, int(round(min_dim * 0.052)))
    next_font_size = max(24, int(round(font_size * 0.68)))
    title_font_size = max(42, int(round(min_dim * 0.068)))
    title_margin_v = max(80, int(round(height * 0.24)))
    margin_v = max(72, int(round(height * 0.11)))
    margin_h = max(44, int(round(width * 0.055)))

    primary_color = theme["primary"]
    secondary_color = theme["secondary_karaoke"] if mode == "karaoke" else theme["base"]
    if mode == "line" and subtitle_style != "classic":
        primary_color = theme["active"]
    outline_color = theme["outline"]
    back_color = theme["back"]
    next_color = theme["next_color"]
    border_w = theme["border"]
    active_cycle: tuple[str, ...] | None = theme.get("active_cycle")

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Roboto,{font_size},{primary_color},{secondary_color},{outline_color},{back_color},-1,0,0,0,100,100,0,0,1,{border_w},2.5,2,{margin_h},{margin_h},{margin_v},1
Style: NextLine,Roboto,{next_font_size},{next_color},{next_color},&H40080B14,&H60080B14,0,0,0,0,100,100,0,0,1,2,0,2,{margin_h},{margin_h},{max(22, margin_v - font_size - 6)},1
Style: SongTitle,Roboto,{title_font_size},{title_color},{title_color},{title_outline_color},&H80000000,-1,0,0,0,100,100,1,0,1,4.0,3.0,8,{margin_h},{margin_h},{title_margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    clean_title = title.strip()
    if clean_title:
        events.append(
            f"Dialogue: 1,0:00:00.00,9:59:59.00,SongTitle,,0,0,0,,{{\\fad(350,350)}}{_escape_ass(clean_title)}"
        )

    for idx, ln in enumerate(lines):
        if not ln.words:
            continue
        start_str = _format_ass_time(ln.start_s)
        end_str = _format_ass_time(ln.end_s)

        if mode == "line":
            if active_cycle:
                colored_words = " ".join(
                    f"{{\\c{active_cycle[(idx + w_i) % len(active_cycle)]}&}}{_escape_ass(w.text)}"
                    for w_i, w in enumerate(ln.words)
                )
                events.append(
                    f"Dialogue: 0,{start_str},{end_str},Main,,0,0,0,,{{\\fad(120,120)}}{colored_words}"
                )
            else:
                text = " ".join(_escape_ass(w.text) for w in ln.words)
                events.append(
                    f"Dialogue: 0,{start_str},{end_str},Main,,0,0,0,,{{\\fad(120,120)}}{text}"
                )
            continue

        if mode == "typewriter":
            words = ln.words
            base_ass = theme["base"]
            for w_idx, w in enumerate(words):
                slice_start = max(ln.start_s, w.start_s)
                slice_end = (
                    max(slice_start + 0.05, words[w_idx + 1].start_s)
                    if w_idx + 1 < len(words)
                    else max(slice_start + 0.25, ln.end_s)
                )
                if slice_end <= slice_start:
                    continue
                active_ass = (
                    active_cycle[(idx + w_idx) % len(active_cycle)]
                    if active_cycle
                    else theme["active"]
                )
                prefix = " ".join(_escape_ass(words[k].text) for k in range(w_idx))
                active = _escape_ass(w.text)
                if prefix:
                    rendered = f"{{\\c{base_ass}&}}{prefix} {{\\c{active_ass}&}}{active}"
                else:
                    rendered = f"{{\\c{active_ass}&}}{active}"
                events.append(
                    f"Dialogue: 0,{_format_ass_time(slice_start)},{_format_ass_time(slice_end)},Main,,0,0,0,,{rendered}"
                )
            continue

        kf_parts: list[str] = []
        cursor = ln.start_s
        for w_idx, w in enumerate(ln.words):
            gap_cs = max(0, int(round((w.start_s - cursor) * 100)))
            if gap_cs > 0:
                kf_parts.append(f"{{\\k{gap_cs}}}")
            dur_cs = max(8, int(round((w.end_s - max(cursor, w.start_s)) * 100)))
            color_tag = (
                f"\\1c{active_cycle[(idx + w_idx) % len(active_cycle)]}&"
                if active_cycle
                else ""
            )
            kf_parts.append(f"{{{color_tag}\\kf{dur_cs}}}{_escape_ass(w.text)} ")
            cursor = max(cursor, w.end_s)
        karaoke_text = "".join(kf_parts).rstrip()
        upcoming: list[str] = []
        for nxt in lines[idx + 1 : idx + 3]:
            if nxt.words:
                nxt_txt = " ".join(_escape_ass(w.text) for w in nxt.words)
                upcoming.append(f"{{\\rNextLine}}{nxt_txt}")
        full_text = karaoke_text + (("\\N" + "\\N".join(upcoming)) if upcoming else "")
        events.append(
            f"Dialogue: 0,{start_str},{end_str},Main,,0,0,0,,{{\\fad(100,100)}}{full_text}"
        )

    return header + "\n".join(events) + "\n"
