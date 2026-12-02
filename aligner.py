"""Audio-based forced lyrics alignment using whisper.cpp (whisper-cli)."""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

from subtitles import SubtitleLine, WordTiming, classify_bracket_line

def _safe_home() -> Path | None:
    env_home = os.environ.get("HOME", "").strip()
    if env_home:
        return Path(env_home)
    try:
        return Path.home()
    except RuntimeError:
        return None


def find_whisper_binary() -> str | None:
    """Return path to whisper-cli if installed."""
    found = shutil.which("whisper-cli")
    if found:
        return found
    home = _safe_home()
    if home:
        candidate = home / "usr" / "bin" / "whisper-cli"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def find_whisper_model() -> Path | None:
    """Return path to ggml-base.bin (or env override) if present."""
    env_model = os.environ.get("WHISPER_MODEL_PATH", "").strip()
    if env_model:
        p = Path(env_model)
        if p.is_file():
            return p
    home = _safe_home()
    if home:
        default_model = home / ".local" / "share" / "whisper.cpp" / "models" / "ggml-base.bin"
        if default_model.is_file():
            return default_model
    return None


def _normalize_text(text: str) -> str:
    """Lowercase, strip accents, and keep only alphanumeric + spaces for fuzzy matching."""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    no_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]", " ", no_accents)
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_timestamp_str(ts: str) -> float:
    """Parse 'HH:MM:SS,mmm' or 'HH:MM:SS.mmm' into seconds."""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) != 3:
        return 0.0
    try:
        h = float(parts[0])
        m = float(parts[1])
        s = float(parts[2])
        return max(0.0, h * 3600.0 + m * 60.0 + s)
    except ValueError:
        return 0.0


def parse_whisper_json(json_path: Path) -> list[tuple[float, float, str]]:
    """Parse whisper-cli -oj JSON output into (start_s, end_s, text) segments."""
    data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    transcription = data.get("transcription") or []
    segments: list[tuple[float, float, str]] = []
    for item in transcription:
        text = (item.get("text") or "").strip()
        if not text:
            continue
        offsets = item.get("offsets")
        if isinstance(offsets, dict) and "from" in offsets and "to" in offsets:
            start_s = max(0.0, float(offsets["from"]) / 1000.0)
            end_s = max(start_s + 0.1, float(offsets["to"]) / 1000.0)
        else:
            timestamps = item.get("timestamps") or {}
            start_s = _parse_timestamp_str(str(timestamps.get("from", "00:00:00,000")))
            end_s = max(
                start_s + 0.1,
                _parse_timestamp_str(str(timestamps.get("to", "00:00:00,000"))),
            )
        segments.append((start_s, end_s, text))
    return segments


def _clean_lyrics_lines(lyrics_text: str) -> list[str]:
    """Strip section headers like **[1. versszak]** and empty lines."""
    lines: list[str] = []
    for raw in lyrics_text.splitlines():
        kind, cleaned = classify_bracket_line(raw)
        if kind == "skip" or not cleaned:
            continue
        lines.append(cleaned)
    return lines


def _build_line_words(line_text: str, start_s: float, end_s: float) -> SubtitleLine:
    """Distribute words proportionally by character length across [start_s, end_s]."""
    raw_words = [w for w in line_text.split() if w]
    if not raw_words:
        return SubtitleLine(start_s=start_s, end_s=end_s, words=[])
    span = max(0.2, end_s - start_s)
    weights = [max(1, len(re.sub(r"\W+", "", w))) for w in raw_words]
    total_w = sum(weights)
    words: list[WordTiming] = []
    cursor = start_s
    for idx, (word, w) in enumerate(zip(raw_words, weights)):
        dur = span * (w / total_w)
        w_end = end_s if idx == len(raw_words) - 1 else min(end_s, cursor + dur)
        words.append(WordTiming(text=word, start_s=cursor, end_s=max(cursor + 0.04, w_end)))
        cursor = w_end
    return SubtitleLine(start_s=start_s, end_s=max(start_s + 0.2, end_s), words=words)


def _extract_whisper_words(
    whisper_segments: list[tuple[float, float, str]]
) -> list[tuple[float, float, str]]:
    """Expand Whisper segments into evenly-spaced normalized word timings."""
    words: list[tuple[float, float, str]] = []
    for s, e, text in whisper_segments:
        raw_words = [w for w in text.split() if _normalize_text(w)]
        if not raw_words:
            continue
        span = max(0.1, e - s)
        step = span / len(raw_words)
        for idx, w in enumerate(raw_words):
            ws = s + idx * step
            we = s + (idx + 1) * step
            words.append((ws, we, _normalize_text(w)))
    return words


def align_clean_lyrics_to_whisper(
    lyrics_text: str,
    whisper_segments: list[tuple[float, float, str]],
    total_duration: float,
    active_start_s: float = 0.0,
    active_end_s: float = 0.0,
) -> list[SubtitleLine]:
    """Align clean lyric lines to Whisper words via SequenceMatcher word-level DP."""
    clean_lines = _clean_lyrics_lines(lyrics_text)
    if not clean_lines:
        return [
            _build_line_words(text, s, e)
            for s, e, text in whisper_segments
            if text.strip()
        ]

    if not whisper_segments:
        return []

    w_words = _extract_whisper_words(whisper_segments)
    if not w_words:
        return []

    # Flatten clean lyrics into words while tracking which line each word belongs to
    lyric_words: list[str] = []
    line_word_ranges: list[tuple[int, int]] = []
    for line in clean_lines:
        start_idx = len(lyric_words)
        for w in line.split():
            nw = _normalize_text(w)
            if nw:
                lyric_words.append(nw)
        line_word_ranges.append((start_idx, len(lyric_words)))

    if not lyric_words:
        return []

    w_word_strs = [w[2] for w in w_words]
    matcher = difflib.SequenceMatcher(None, lyric_words, w_word_strs, autojunk=False)

    # Map matched lyric word indices -> (start_s, end_s)
    word_times: list[tuple[float, float] | None] = [None] * len(lyric_words)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                word_times[i1 + k] = (w_words[j1 + k][0], w_words[j1 + k][1])
        elif tag == "replace" and (i2 - i1) > 0 and (j2 - j1) > 0:
            # Proportional span across replaced block
            block_s = w_words[j1][0]
            block_e = w_words[j2 - 1][1]
            count = i2 - i1
            step = max(0.08, (block_e - block_s) / count)
            for k in range(count):
                word_times[i1 + k] = (block_s + k * step, block_s + (k + 1) * step)

    # Interpolate any remaining unmapped words
    eff_start = max(0.0, active_start_s)
    eff_end = (
        active_end_s
        if active_end_s > eff_start + 1.0
        else max(eff_start + 1.0, total_duration)
    )
    mapped_idxs = [i for i, t in enumerate(word_times) if t is not None]
    if not mapped_idxs:
        w_start = w_words[0][0]
        w_end = max(w_start + 1.0, w_words[-1][1])
        step = (w_end - w_start) / len(lyric_words)
        for i in range(len(lyric_words)):
            word_times[i] = (w_start + i * step, w_start + (i + 1) * step)
    else:
        first_m = mapped_idxs[0]
        if first_m > 0:
            first_s = word_times[first_m][0]  # type: ignore[index]
            span_s = min(eff_start, max(0.0, first_s - first_m * 0.45))
            step = max(0.08, (first_s - span_s) / first_m)
            for i in range(first_m):
                word_times[i] = (span_s + i * step, span_s + (i + 1) * step)

        for pos in range(len(mapped_idxs) - 1):
            li = mapped_idxs[pos]
            ri = mapped_idxs[pos + 1]
            gap = ri - li - 1
            if gap > 0:
                ls = word_times[li][1]  # type: ignore[index]
                rs = word_times[ri][0]  # type: ignore[index]
                step = max(0.08, (rs - ls) / gap)
                for k in range(1, gap + 1):
                    word_times[li + k] = (ls + (k - 1) * step, ls + k * step)

        last_m = mapped_idxs[-1]
        if last_m < len(lyric_words) - 1:
            rem = len(lyric_words) - 1 - last_m
            last_e = word_times[last_m][1]  # type: ignore[index]
            tail_e = max(last_e + rem * 0.35, eff_end)
            step = (tail_e - last_e) / rem
            for k in range(1, rem + 1):
                word_times[last_m + k] = (last_e + (k - 1) * step, last_e + k * step)

    result: list[SubtitleLine] = []
    for line_text, (s_idx, e_idx) in zip(clean_lines, line_word_ranges):
        if s_idx >= e_idx:
            continue
        line_s = word_times[s_idx][0]  # type: ignore[index]
        line_e = max(line_s + 0.25, word_times[e_idx - 1][1])  # type: ignore[index]
        result.append(_build_line_words(line_text, line_s, line_e))
    return result


def extract_vocal_wav(audio_path: Path, wav_path: Path) -> bool:
    """Convert audio to 16 kHz mono vocal-filtered WAV for Whisper."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(audio_path),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-af",
        "pan=mono|c0=0.5*c0+0.5*c1,highpass=f=160,lowpass=f=4500,dynaudnorm",
        str(wav_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc.returncode == 0 and wav_path.is_file()


def align_lyrics_with_whisper(
    audio_path: Path,
    lyrics_text: str,
    tmp_dir: Path,
    total_duration: float,
    active_start_s: float = 0.0,
    active_end_s: float = 0.0,
) -> list[SubtitleLine] | None:
    """Run whisper-cli on vocal-filtered audio and align clean lyrics."""
    whisper_bin = find_whisper_binary()
    model_path = find_whisper_model()
    if not whisper_bin or not model_path:
        return None

    wav_path = tmp_dir / "whisper_vocal_16k.wav"
    if not extract_vocal_wav(audio_path, wav_path):
        return None

    out_prefix = tmp_dir / "whisper_out"
    clean_lines = _clean_lyrics_lines(lyrics_text) if lyrics_text.strip() else []
    prompt_seed = " ".join(clean_lines[:12])[:400]

    threads = str(min(8, max(2, os.cpu_count() or 4)))
    lang = "hu" if re.search(r"[áéíóöőúüűÁÉÍÓÖŐÚÜŰ]", lyrics_text) else "auto"
    cmd = [
        whisper_bin,
        "-m",
        str(model_path),
        "-f",
        str(wav_path),
        "-l",
        lang,
        "-t",
        threads,
        "-bs",
        "1",
        "-bo",
        "1",
        "-nf",
        "-sow",
        "-oj",
        "-of",
        str(out_prefix),
        "-np",
    ]
    if prompt_seed:
        cmd.extend(["--prompt", prompt_seed])

    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=240
        )
    except subprocess.TimeoutExpired:
        print("[whisper] timeout expired", flush=True)
        return None
    json_path = Path(f"{out_prefix}.json")
    if proc.returncode != 0 or not json_path.is_file():
        print(f"[whisper] failed rc={proc.returncode}", flush=True)
        return None

    segments = parse_whisper_json(json_path)
    print(f"[whisper] segments={len(segments)}", flush=True)
    if not segments:
        return None

    if clean_lines:
        return align_clean_lyrics_to_whisper(
            lyrics_text=lyrics_text,
            whisper_segments=segments,
            total_duration=total_duration,
            active_start_s=active_start_s,
            active_end_s=active_end_s,
        )

    return [
        _build_line_words(text, s, e)
        for s, e, text in segments
        if text.strip()
    ]
