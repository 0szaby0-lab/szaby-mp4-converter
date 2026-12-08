#!/usr/bin/env python3
"""Szaby MP4 Videó Stúdió: audio / Suno link -> single MP4 (or source audio) with automatic cleanup."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bottle import Bottle, HTTPResponse, request, response, static_file

_ENV_FILE = Path(__file__).resolve().parent / ".env"
if _ENV_FILE.is_file():
    for _line in _ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            _k = _k.lstrip("\ufeff").strip()
            if _k:
                os.environ.setdefault(_k, _v.strip().strip('"').strip("'"))
from subtitles import (
    build_ass_subtitles,
    group_aligned_words,
    lines_to_lrc,
    parse_lyrics_input,
    shift_lines,
)
from suno_client import (
    DEFAULT_HEADERS,
    SunoError,
    UUID_RE,
    discover_suno_songs,
    download_suno_audio,
    fetch_rights,
    get_effective_suno_jwt,
    is_allowed_cdn_url,
    is_allowed_suno_page_url,
    load_aligned_lyrics,
    load_clip_meta,
    media_candidates,
    proxy_cdn_fetch,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
IS_SERVERLESS = bool(
    os.environ.get("VERCEL")
    or os.environ.get("VERCEL_ENV")
    or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
)
OUTPUT_DIR = (
    Path(tempfile.gettempdir()) / "szaby_mp4_output"
    if IS_SERVERLESS
    else BASE_DIR / "output"
)
try:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    OUTPUT_DIR = Path(tempfile.gettempdir()) / "szaby_mp4_output"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_AUDIO = {".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac", ".webm", ".opus"}
ALLOWED_IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_ASPECTS = {"original", "square", "landscape", "portrait"}
ALLOWED_BITRATES = {"192k", "256k", "320k"}
ALLOWED_OUTPUT_FORMATS = {"mp4", "mp3", "audio"}
ALLOWED_SUBTITLE_MODES = {"karaoke", "typewriter", "line"}
ALLOWED_SUBTITLE_STYLES = {
    "classic",
    "christmas_gold",
    "christmas_candy",
    "christmas_ice",
    "christmas_pine",
    "christmas_neon",
}
ALLOWED_TITLE_STYLES = {
    "auto",
    "christmas_gold",
    "christmas_candy",
    "christmas_ice",
    "christmas_pine",
    "christmas_ruby",
}
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "square": (1080, 1080),
    "landscape": (1920, 1080),
    "portrait": (1080, 1920),
}


@dataclass
class Job:
    id: str
    status: str = "queued"
    stage: str = "Várakozás..."
    progress: int = 0
    title: str = "Videó"
    artist: str = ""
    filename: str = ""
    output_path: Path | None = None
    mimetype: str = "video/mp4"
    output_format: str = "mp4"
    size_bytes: int = 0
    error: str = ""
    created_at: float = field(default_factory=time.time)
    downloaded_at: float | None = None


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def cleanup_old_jobs(max_age_seconds: int = 3600, post_download_ttl: int = 300) -> None:
    now = time.time()
    with JOBS_LOCK:
        stale = [
            jid
            for jid, job in JOBS.items()
            if (job.downloaded_at is not None and now - job.downloaded_at >= post_download_ttl)
            or (now - job.created_at >= max_age_seconds)
        ]
        for jid in stale:
            job = JOBS.pop(jid)
            if job.output_path and job.output_path.exists():
                job.output_path.unlink(missing_ok=True)


def cleanup_orphaned_outputs(max_age_seconds: int = 3600) -> None:
    now = time.time()
    for path in OUTPUT_DIR.iterdir():
        if not path.is_file():
            continue
        try:
            if now - path.stat().st_mtime >= max_age_seconds:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def start_cleanup_loop() -> None:
    cleanup_orphaned_outputs()

    def _loop() -> None:
        while True:
            time.sleep(15)
            cleanup_old_jobs()

    threading.Thread(target=_loop, daemon=True).start()


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "_", name).strip(" .")
    return cleaned or "video"


def download_remote_file(url: str, dest: Path) -> int:
    if not (is_allowed_cdn_url(url) or is_allowed_suno_page_url(url)):
        raise ValueError("Nem engedélyezett távoli URL.")
    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        return total
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            from suno_client import _http_get

            data, _ = _http_get(url, timeout=60)
            dest.write_bytes(data)
            return len(data)
        raise


def probe_audio_metadata(audio_path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "duration": None,
        "audio_codec": "",
        "suno_id": None,
        "title": "",
        "artist": "",
        "lyrics": "",
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            proc = subprocess.run(
                [ffmpeg, "-i", str(audio_path)],
                capture_output=True,
                text=True,
            )
            stderr_txt = proc.stderr or ""
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_txt)
            if m:
                result["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            cm = re.search(r"Audio:\s*([a-zA-Z0-9_]+)", stderr_txt)
            if cm:
                result["audio_codec"] = cm.group(1).lower()
        return result
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(audio_path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return result
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return result

    fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []

    dur_candidates = [fmt.get("duration")]
    for stream in streams:
        if isinstance(stream, dict) and stream.get("codec_type") == "audio":
            if not result["audio_codec"] and stream.get("codec_name"):
                result["audio_codec"] = str(stream["codec_name"]).lower()
            dur_candidates.append(stream.get("duration"))
    for raw_dur in dur_candidates:
        try:
            dur_val = float(raw_dur)
            if dur_val > 0:
                result["duration"] = dur_val
                break
        except (TypeError, ValueError):
            continue

    raw_tags: dict[str, Any] = {}
    if isinstance(fmt.get("tags"), dict):
        raw_tags.update(fmt["tags"])
    for stream in streams:
        if isinstance(stream, dict) and isinstance(stream.get("tags"), dict):
            raw_tags.update(stream["tags"])
    tags = {str(k).lower(): str(v).strip() for k, v in raw_tags.items() if v is not None}

    result["title"] = tags.get("title", "")
    result["artist"] = tags.get("artist") or tags.get("album_artist", "")
    result["lyrics"] = (
        tags.get("lyrics")
        or tags.get("unsyncedlyrics")
        or tags.get("lyrics-eng")
        or ""
    )

    for tag_key in ("comment", "purl", "description", "lyrics"):
        val = tags.get(tag_key, "")
        m = re.search(r"id=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", val, re.I)
        if m:
            result["suno_id"] = m.group(1)
            break
    if not result["suno_id"]:
        for tag_key in ("comment", "purl"):
            val = tags.get(tag_key, "")
            if "suno" in val.lower():
                m = UUID_RE.search(val)
                if m:
                    result["suno_id"] = m.group(1)
                    break

    return result


def probe_audio_active_span(
    audio_path: Path, duration: float | None
) -> tuple[float | None, float | None]:
    """Detect vocal-band onset and outro fadeout using 0.5s RMS energy windows."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, None
    proc = subprocess.run(
        [
            ffmpeg,
            "-v",
            "quiet",
            "-i",
            str(audio_path),
            "-af",
            (
                "highpass=f=280,lowpass=f=3200,aresample=16000,"
                "asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,"
                "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
            ),
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None, None

    samples: list[tuple[float, float]] = []
    cur_t = 0.0
    for line in proc.stdout.splitlines():
        if "pts_time:" in line:
            m = re.search(r"pts_time:([0-9.]+)", line)
            if m:
                cur_t = float(m.group(1))
        elif "lavfi.astats.Overall.RMS_level=" in line:
            raw_val = line.split("=", 1)[1].strip()
            try:
                db = float(raw_val)
            except ValueError:
                db = -90.0
            if db != db or db < -80.0:  # NaN or -inf
                db = -80.0
            samples.append((cur_t, db))

    audible = sorted(db for _, db in samples if db > -58.0)
    if len(audible) < 6:
        return None, None

    med_db = audible[len(audible) // 2]
    total_dur = duration if duration and duration > 0 else (samples[-1][0] + 0.5)

    active_start: float | None = None
    onset_thresh = med_db - 8.5
    onset_cap = min(22.0, total_dur * 0.25)
    for idx, (t, db) in enumerate(samples):
        if t > onset_cap:
            break
        if db >= onset_thresh:
            next_ok = idx + 1 >= len(samples) or samples[idx + 1][1] >= onset_thresh - 2.0
            if next_ok:
                active_start = t
                break

    active_end: float | None = None
    outro_thresh = med_db - 8.0
    for t, db in reversed(samples):
        if t < total_dur * 0.65:
            break
        if db >= outro_thresh:
            active_end = min(total_dur, t + 1.0)
            break

    return active_start, active_end


def extract_embedded_cover(audio_path: Path, dest: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(audio_path), "-an", "-vcodec", "copy", str(dest)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0


def generate_fallback_cover(dest: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=#131722:s=1024x1024:d=1",
            "-frames:v",
            "1",
            str(dest),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0 and dest.exists()


def probe_cover_output_size(cover_path: Path, aspect: str) -> tuple[int, int]:
    if aspect in ASPECT_DIMENSIONS:
        return ASPECT_DIMENSIONS[aspect]
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                str(cover_path),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            try:
                for stream in json.loads(proc.stdout).get("streams", []):
                    w = int(stream.get("width") or 0)
                    h = int(stream.get("height") or 0)
                    if w > 0 and h > 0:
                        scale = min(1.0, 1920.0 / max(w, h))
                        out_w = max(2, (int(w * scale) // 2) * 2)
                        out_h = max(2, (int(h * scale) // 2) * 2)
                        return out_w, out_h
            except Exception:
                pass
    else:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            proc = subprocess.run(
                [ffmpeg, "-i", str(cover_path)],
                capture_output=True,
                text=True,
            )
            m = re.search(r"Video:.*?,\s*(\d+)x(\d+)", proc.stderr or "")
            if m:
                w, h = int(m.group(1)), int(m.group(2))
                if w > 0 and h > 0:
                    scale = min(1.0, 1920.0 / max(w, h))
                    out_w = max(2, (int(w * scale) // 2) * 2)
                    out_h = max(2, (int(h * scale) // 2) * 2)
                    return out_w, out_h
    return (1080, 1080)


def _ass_filter_expr(ass_path: Path) -> str:
    escaped = str(ass_path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
    fonts_dir = "/system/fonts"
    if Path(fonts_dir).is_dir():
        return f"ass='{escaped}':fontsdir='{fonts_dir}'"
    return f"ass='{escaped}'"


def _christmas_frame_filter() -> str:
    return (
        "vignette=PI/5,"
        "drawbox=x=12:y=12:w=iw-24:h=ih-24:color=#b91c1c@0.85:t=8,"
        "drawbox=x=24:y=24:w=iw-48:h=ih-48:color=#fbbf24@0.82:t=3"
    )


def build_video_filter_args(
    aspect: str, ass_path: Path | None = None, *, christmas_frame: bool = False
) -> list[str]:
    frame_suffix = f",{_christmas_frame_filter()}" if christmas_frame else ""
    ass_suffix = f",{_ass_filter_expr(ass_path)}" if ass_path else ""
    if aspect in ASPECT_DIMENSIONS:
        width, height = ASPECT_DIMENSIONS[aspect]
        filter_complex = (
            f"[0:v]format=yuv420p,split=2[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur=25:4[b];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)/2{frame_suffix}{ass_suffix},setsar=1,format=yuv420p[v]"
        )
        return ["-filter_complex", filter_complex, "-map", "[v]", "-map", "1:a"]

    # "original": keep aspect ratio, even dimensions, cap oversized images at 1920px
    vf = (
        "scale='min(1920,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2{frame_suffix}{ass_suffix},setsar=1,format=yuv420p"
    )
    return ["-vf", vf]


def _apply_christmas_frame_pil(image_path: Path) -> bool:
    """Render rich Christmas garland, glowing fairy lights, holly & snowflakes onto cover image."""
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except ImportError:
        return False
    import math

    try:
        with Image.open(image_path) as src:
            base = src.convert("RGBA")
        w, h = base.size
        min_dim = min(w, h)
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        glow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        gdraw = ImageDraw.Draw(glow_layer)

        # Warm crimson-gold double frame
        pad1 = max(12, int(round(min_dim * 0.018)))
        pad2 = pad1 + max(10, int(round(min_dim * 0.014)))
        t1 = max(5, int(round(min_dim * 0.007)))
        t2 = max(2, int(round(min_dim * 0.003)))
        draw.rectangle([pad1, pad1, w - pad1, h - pad1], outline=(185, 28, 28, 225), width=t1)
        draw.rectangle([pad2, pad2, w - pad2, h - pad2], outline=(251, 191, 36, 220), width=t2)

        # Top draped evergreen garland & glowing fairy lights
        swags = 3
        bulb_colors = [
            (239, 68, 68, 255),
            (250, 204, 21, 255),
            (34, 197, 94, 255),
            (125, 211, 252, 255),
        ]
        wire_pts: list[tuple[float, float]] = []
        steps = 48
        x_start = float(pad2)
        x_end = float(w - pad2)
        sag = max(22.0, min_dim * 0.042)
        y_top = float(pad2 + 6)
        for i in range(steps + 1):
            u = i / steps
            px = x_start + (x_end - x_start) * u
            swag_u = (u * swags) % 1.0
            py = y_top + math.sin(swag_u * math.pi) * sag
            wire_pts.append((px, py))
        for i in range(len(wire_pts) - 1):
            draw.line([wire_pts[i], wire_pts[i + 1]], fill=(20, 83, 45, 235), width=max(3, int(min_dim * 0.005)))

        # Pine needles along the garland
        needle_len = max(10, int(min_dim * 0.016))
        for i in range(1, len(wire_pts), 2):
            px, py = wire_pts[i]
            for ang in (-2.4, -1.9, -1.2, 1.2, 1.9, 2.4):
                nx = px + math.cos(ang) * needle_len
                ny = py + math.sin(ang) * needle_len * 0.7
                draw.line([(px, py), (nx, ny)], fill=(22, 101, 52, 190), width=max(1, int(min_dim * 0.0022)))

        # Glowing bulbs hanging along the garland
        bulb_r = max(5, int(min_dim * 0.0085))
        for idx in range(2, len(wire_pts) - 1, 3):
            px, py = wire_pts[idx]
            col = bulb_colors[(idx // 3) % len(bulb_colors)]
            gr = bulb_r * 3.0
            gdraw.ellipse([px - gr, py + 4 - gr, px + gr, py + 4 + gr], fill=(col[0], col[1], col[2], 145))
            draw.rectangle([px - 2, py - 1, px + 2, py + 3], fill=(71, 85, 105, 240))
            draw.ellipse([px - bulb_r, py + 2, px + bulb_r, py + 2 + bulb_r * 2], fill=col)
            draw.ellipse([px - bulb_r * 0.4, py + 4, px + bulb_r * 0.1, py + 4 + bulb_r * 0.6], fill=(255, 255, 255, 200))

        # Corner holly leaves + red berries + snowflakes
        def draw_holly(cx: float, cy: float, flip_x: float = 1.0) -> None:
            leaf_r = max(14.0, min_dim * 0.022)
            for ang_deg in (20, 68):
                ang = math.radians(ang_deg)
                lx = cx + flip_x * math.cos(ang) * leaf_r
                ly = cy + math.sin(ang) * leaf_r
                poly = [
                    (cx, cy),
                    (cx + flip_x * math.cos(ang - 0.35) * leaf_r * 0.7, cy + math.sin(ang - 0.35) * leaf_r * 0.7),
                    (lx, ly),
                    (cx + flip_x * math.cos(ang + 0.35) * leaf_r * 0.7, cy + math.sin(ang + 0.35) * leaf_r * 0.7),
                ]
                draw.polygon(poly, fill=(21, 128, 61, 235), outline=(134, 239, 172, 160))
            br = max(4.0, min_dim * 0.0065)
            for bx, by in ((0, 0), (flip_x * br * 1.4, br * 0.5), (flip_x * br * 0.5, br * 1.4)):
                draw.ellipse([cx + bx - br, cy + by - br, cx + bx + br, cy + by + br], fill=(220, 38, 38, 250))

        draw_holly(pad2 + 10, pad2 + 12, 1.0)
        draw_holly(w - pad2 - 10, pad2 + 12, -1.0)

        def draw_flake(cx: float, cy: float, r: float, alpha: int) -> None:
            lw = max(1, int(round(r * 0.13)))
            for a in range(6):
                ang = a * math.pi / 3.0
                ex = cx + math.sin(ang) * r
                ey = cy - math.cos(ang) * r
                draw.line([(cx, cy), (ex, ey)], fill=(255, 255, 255, alpha), width=lw)
                mx = cx + math.sin(ang) * (r * 0.56)
                my = cy - math.cos(ang) * (r * 0.56)
                for b_off in (-0.55, 0.55):
                    bx = mx + math.sin(ang + b_off) * (r * 0.28)
                    by = my - math.cos(ang + b_off) * (r * 0.28)
                    draw.line([(mx, my), (bx, by)], fill=(255, 255, 255, alpha), width=lw)

        flake_r = max(14.0, min_dim * 0.022)
        c_off = pad2 + max(28.0, min_dim * 0.045)
        draw_flake(c_off, h - c_off, flake_r, 205)
        draw_flake(w - c_off, h - c_off, flake_r, 205)
        draw_flake(c_off + flake_r * 1.6, pad2 + flake_r * 2.4, flake_r * 0.72, 175)
        draw_flake(w - c_off - flake_r * 1.6, pad2 + flake_r * 2.4, flake_r * 0.72, 175)

        # Edge golden & snowy bokeh sparkles (avoid center cover & bottom subtitle zone)
        for i in range(28):
            sx = ((math.sin(i * 12.9898) * 43758.5453) % 1.0 + 1.0) % 1.0
            sy = ((math.sin(i * 78.233) * 24634.6345) % 1.0 + 1.0) % 1.0
            if 0.14 < sx < 0.86 and 0.14 < sy < 0.86:
                continue
            sr = max(2.0, min_dim * (0.003 + (i % 4) * 0.0018))
            px, py = sx * w, sy * h
            col = (253, 224, 71, 130) if i % 2 == 0 else (255, 255, 255, 135)
            gdraw.ellipse([px - sr * 1.8, py - sr * 1.8, px + sr * 1.8, py + sr * 1.8], fill=col)

        glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=max(4, min_dim * 0.008)))
        composed = Image.alpha_composite(base, glow_layer)
        composed = Image.alpha_composite(composed, overlay).convert("RGB")
        composed.save(image_path, format="PNG")
        return True
    except Exception:
        return False


def _precomposite_cover(
    ffmpeg: str,
    cover_path: Path,
    dest_path: Path,
    *,
    aspect: str,
    christmas_frame: bool,
) -> bool:
    """Render static blurred-bg / framed cover once so main encoding avoids per-frame boxblur."""
    filter_args = build_video_filter_args(aspect, ass_path=None, christmas_frame=False)
    # Replace -map "[v]" -map "1:a" when used on single image without audio
    fixed_args: list[str] = []
    skip_next = False
    for idx, arg in enumerate(filter_args):
        if skip_next:
            skip_next = False
            continue
        if arg == "-map" and idx + 1 < len(filter_args) and filter_args[idx + 1] == "1:a":
            skip_next = True
            continue
        fixed_args.append(arg)
    cmd = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-i",
        str(cover_path),
        *fixed_args,
        "-frames:v",
        "1",
        str(dest_path),
    ]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not dest_path.exists() or dest_path.stat().st_size == 0:
        return False
    if christmas_frame and not _apply_christmas_frame_pil(dest_path):
        # Fallback to FFmpeg-only Christmas frame if Pillow is unavailable
        fb_path = dest_path.with_name(dest_path.stem + "_fb.png")
        fb_cmd = [
            ffmpeg,
            "-nostdin",
            "-y",
            "-i",
            str(dest_path),
            "-vf",
            _christmas_frame_filter(),
            "-frames:v",
            "1",
            str(fb_path),
        ]
        fb_proc = subprocess.run(fb_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if fb_proc.returncode == 0 and fb_path.exists() and fb_path.stat().st_size > 0:
            fb_path.replace(dest_path)
    return True


def convert_to_mp4(
    job: Job,
    audio_path: Path,
    cover_path: Path,
    mp4_path: Path,
    duration: float | None,
    *,
    aspect: str = "original",
    bitrate: str = "192k",
    ass_path: Path | None = None,
    subtitle_mode: str = "karaoke",
    christmas_frame: bool = False,
    audio_codec: str = "",
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Az ffmpeg nincs telepítve a rendszeren.")

    if ass_path is None:
        fps = "10"
    elif subtitle_mode == "line":
        fps = "10"
    else:
        fps = "12"

    effective_cover = cover_path
    precomposited_path: Path | None = None
    if aspect in ASPECT_DIMENSIONS or christmas_frame:
        candidate = mp4_path.parent / f"{job.id}_precomp.png"
        if _precomposite_cover(
            ffmpeg, cover_path, candidate, aspect=aspect, christmas_frame=christmas_frame
        ):
            effective_cover = candidate
            precomposited_path = candidate

    if precomposited_path is not None:
        filter_args = build_video_filter_args("original", ass_path=ass_path, christmas_frame=False)
    else:
        filter_args = build_video_filter_args(aspect, ass_path=ass_path, christmas_frame=christmas_frame)

    can_copy_audio = audio_codec == "aac" and audio_path.suffix.lower() in (".m4a", ".aac", ".mp4")
    audio_args = ["-c:a", "copy"] if can_copy_audio else ["-c:a", "aac", "-b:a", bitrate]
    still_args = ["-r", fps, "-vsync", "cfr", "-g", "50", "-sc_threshold", "0"]

    chunk_path: Path | None = None
    mux_done = False
    if ass_path is None and (duration is None or duration > 5.0):
        chunk_candidate = mp4_path.parent / f"{job.id}_chunk.mp4"
        chunk_filter = build_video_filter_args("original", ass_path=None, christmas_frame=False)
        chunk_cmd = [
            ffmpeg,
            "-nostdin",
            "-y",
            "-loop",
            "1",
            "-framerate",
            fps,
            "-i",
            str(effective_cover),
            *chunk_filter,
            "-frames:v",
            "50",
            "-r",
            fps,
            "-vsync",
            "cfr",
            "-g",
            "50",
            "-sc_threshold",
            "0",
            "-c:v",
            "libx264",
            "-tune",
            "stillimage",
            "-preset",
            "veryfast",
            "-crf",
            "24",
            "-threads",
            "0",
            "-an",
            str(chunk_candidate),
        ]
        c_proc = subprocess.run(
            chunk_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        if c_proc.returncode == 0 and chunk_candidate.exists() and chunk_candidate.stat().st_size > 0:
            chunk_path = chunk_candidate
            job.progress = 70
            mux_cmd = [
                ffmpeg,
                "-nostdin",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(chunk_path),
                "-i",
                str(audio_path),
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-c:v",
                "copy",
                *audio_args,
                "-movflags",
                "+faststart",
                *(["-t", f"{duration:.3f}"] if duration else ["-shortest"]),
                str(mp4_path),
            ]
            m_proc = subprocess.run(
                mux_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if m_proc.returncode == 0 and mp4_path.exists() and mp4_path.stat().st_size > 0:
                job.progress = 98
                mux_done = True
            else:
                mp4_path.unlink(missing_ok=True)

    stderr_out = ""
    code = 0 if mux_done else 1
    if not mux_done:
        cmd = [
            ffmpeg,
            "-nostdin",
            "-y",
            "-loop",
            "1",
            "-framerate",
            fps,
            "-i",
            str(effective_cover),
            "-i",
            str(audio_path),
            *filter_args,
            *still_args,
            "-c:v",
            "libx264",
            "-tune",
            "stillimage",
            "-preset",
            "veryfast",
            "-crf",
            "24",
            "-threads",
            "0",
            *audio_args,
            "-movflags",
            "+faststart",
            *(["-t", f"{duration:.3f}"] if duration else ["-shortest"]),
            "-progress",
            "pipe:1",
            "-nostats",
            str(mp4_path),
        ]

        stderr_chunks: list[str] = []

        def _drain_stderr(pipe: Any) -> None:
            if pipe is None:
                return
            try:
                stderr_chunks.append(pipe.read())
            except Exception:
                pass

        with subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        ) as proc:
            err_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
            err_thread.start()
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us=") and duration and duration > 0:
                    try:
                        us = int(line.split("=", 1)[1])
                        pct = min(98, max(25, int(25 + (us / (duration * 1_000_000)) * 73)))
                        job.progress = pct
                    except ValueError:
                        pass
            err_thread.join(timeout=5)
            stderr_out = "".join(stderr_chunks)
            code = proc.wait()

    if chunk_path is not None:
        chunk_path.unlink(missing_ok=True)
    if precomposited_path is not None:
        precomposited_path.unlink(missing_ok=True)
    if code != 0 or not mp4_path.exists():
        tail = "\n".join(stderr_out.strip().splitlines()[-5:])
        raise RuntimeError(f"FFmpeg konvertálási hiba: {tail or code}")


def _resolve_suno_song(
    suno_url: str, selected_song_id: str, jwt: str | None
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if selected_song_id and UUID_RE.fullmatch(selected_song_id):
        songs = discover_suno_songs(selected_song_id, jwt=jwt, max_songs=1)
        entry = songs[0]
        return entry["song_id"], entry["meta"], entry
    songs = discover_suno_songs(suno_url, jwt=jwt, max_songs=10)
    entry = songs[0]
    return entry["song_id"], entry["meta"], entry


def probe_cover_title_colors(cover_path: Path | None) -> tuple[str, str]:
    """Sample upper-middle of cover image to pick high-contrast ASS BGR title colors."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not cover_path or not cover_path.exists():
        return ("&H00FFFFFF", "&HB0000000")
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(cover_path),
                "-vf",
                "crop=iw*0.6:ih*0.22:iw*0.2:ih*0.18,scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        if proc.returncode == 0 and len(proc.stdout) >= 3:
            r, g, b = proc.stdout[0], proc.stdout[1], proc.stdout[2]
            luma = 0.299 * r + 0.587 * g + 0.114 * b
            if luma > 130:
                return ("&H0012151F", "&H90FFFFFF")
            # Complementary bright color for dark/medium backgrounds (ASS BGR)
            cr = min(255, max(165, 255 - r + 50))
            cg = min(255, max(165, 255 - g + 50))
            cb = min(255, max(165, 255 - b + 50))
            return (f"&H00{cb:02X}{cg:02X}{cr:02X}", "&HB0000000")
    except Exception:
        pass
    return ("&H00FFFFFF", "&HB0000000")


TITLE_STYLE_ASS_COLORS: dict[str, tuple[str, str]] = {
    "christmas_gold": ("&H0047E0FD", "&H201D1D7F"),
    "christmas_candy": ("&H00FFFFFF", "&H202626DC"),
    "christmas_ice": ("&H00FDE6BA", "&H206E4A0C"),
    "christmas_pine": ("&H008AF0FE", "&H202D5314"),
    "christmas_ruby": ("&H004444EF", "&H2015CCFA"),
}


def resolve_title_style_colors(
    title_style: str, cover_path: Path | None
) -> tuple[str, str]:
    """Return ASS BGR (fill, outline) colors for selected title style or adaptive auto."""
    if title_style in TITLE_STYLE_ASS_COLORS:
        return TITLE_STYLE_ASS_COLORS[title_style]
    return probe_cover_title_colors(cover_path)


def run_job(
    job: Job,
    tmp_dir: Path,
    audio_file: Path | None,
    cover_file: Path | None,
    suno_url: str,
    *,
    selected_song_id: str = "",
    jwt: str | None = None,
    custom_title: str = "",
    aspect: str = "original",
    bitrate: str = "192k",
    output_format: str = "mp4",
    prefer_direct_mp4: bool = False,
    enable_subtitles: bool = False,
    subtitle_mode: str = "karaoke",
    subtitle_style: str = "classic",
    lyrics_text: str = "",
    subtitle_offset: float = 0.0,
    enable_title_overlay: bool = False,
    title_style: str = "auto",
    enable_christmas_frame: bool = False,
) -> None:
    try:
        jwt = get_effective_suno_jwt(jwt)
        cleanup_old_jobs()
        suno_entry: dict[str, Any] | None = None
        suno_meta: dict[str, Any] | None = None
        song_id = ""
        suno_lyrics = ""

        # Case 1: Suno source (URL or selected song_id, without local audio upload)
        if audio_file is None:
            if not suno_url and not selected_song_id:
                raise ValueError("Adj meg egy hangfájlt vagy egy Suno linket.")
            job.status = "running"
            job.stage = "Suno metaadatok lekérése..."
            job.progress = 8
            song_id, suno_meta, suno_entry = _resolve_suno_song(suno_url, selected_song_id, jwt)

            resolved_title = custom_title or suno_entry["title"] or song_id
            job.title = sanitize_filename(resolved_title)
            job.artist = suno_entry.get("artist", "")
            suno_lyrics = suno_entry.get("lyrics", "")

            # Optional direct MP4 fast path (only if requested, no overlays/subtitles, MP4 output, original aspect, no custom cover)
            video_url = suno_entry.get("video_url", "")
            if (
                prefer_direct_mp4
                and not enable_subtitles
                and not enable_title_overlay
                and not enable_christmas_frame
                and output_format == "mp4"
                and aspect == "original"
                and cover_file is None
                and video_url
                and is_allowed_cdn_url(video_url)
            ):
                out_mp4 = OUTPUT_DIR / f"{job.id}.mp4"
                try:
                    job.stage = "Közvetlen Suno videó letöltése..."
                    job.progress = 45
                    download_remote_file(video_url, out_mp4)
                    if out_mp4.exists() and out_mp4.stat().st_size > 1024:
                        job.output_path = out_mp4
                        job.mimetype = "video/mp4"
                        job.filename = f"{job.title}.mp4"
                        job.size_bytes = out_mp4.stat().st_size
                        job.progress = 100
                        job.stage = "Kész!"
                        job.status = "done"
                        return
                except Exception:
                    out_mp4.unlink(missing_ok=True)

            def _update_stage(msg: str) -> None:
                job.stage = msg
                if job.progress < 22:
                    job.progress += 4

            audio_bytes, audio_ext = download_suno_audio(
                suno_meta, song_id, jwt=jwt, on_status=_update_stage
            )

            if output_format == "audio":
                out_audio = OUTPUT_DIR / f"{job.id}.{audio_ext}"
                out_audio.write_bytes(audio_bytes)
                job.output_path = out_audio
                job.mimetype = "audio/webm" if audio_ext == "webm" else "audio/mp4"
                job.filename = f"{job.title}.{audio_ext}"
                job.size_bytes = out_audio.stat().st_size
                job.progress = 100
                job.stage = "Kész! Eredeti Suno hang elmentve."
                job.status = "done"
                return

            dl_audio = tmp_dir / f"suno_audio.{audio_ext}"
            dl_audio.write_bytes(audio_bytes)
            audio_file = dl_audio

            if cover_file is None and suno_entry.get("image_url"):
                job.stage = "Borítókép letöltése..."
                job.progress = 22
                dl_cover = tmp_dir / "suno_cover.jpeg"
                try:
                    download_remote_file(suno_entry["image_url"], dl_cover)
                    if dl_cover.exists() and dl_cover.stat().st_size > 0:
                        cover_file = dl_cover
                except Exception:
                    dl_cover.unlink(missing_ok=True)

        # Case 2: Convert local or downloaded audio -> MP4
        job.status = "running"
        job.stage = "Hangfájl elemzése..."
        job.progress = max(job.progress, 14)
        probed = probe_audio_metadata(audio_file)
        duration: float | None = probed["duration"]

        if output_format == "audio":
            ext = audio_file.suffix.lstrip(".") or "m4a"
            out_audio = OUTPUT_DIR / f"{job.id}.{ext}"
            shutil.copyfile(audio_file, out_audio)
            final_title = custom_title or probed["title"] or job.title
            job.title = sanitize_filename(final_title)
            job.output_path = out_audio
            job.mimetype = "audio/webm" if ext == "webm" else "audio/octet-stream"
            job.filename = f"{job.title}.{ext}"
            job.size_bytes = out_audio.stat().st_size
            job.progress = 100
            job.stage = "Kész!"
            job.status = "done"
            return

        if not custom_title and job.title == "Videó" and probed["title"]:
            job.title = sanitize_filename(probed["title"])
        if not job.artist and probed["artist"]:
            job.artist = probed["artist"]

        # Cover & Suno metadata resolution when local audio was uploaded
        if (cover_file is None or (enable_subtitles and not song_id)) and (suno_url or selected_song_id):
            try:
                job.stage = "Suno adatok lekérése..."
                sid, _, entry = _resolve_suno_song(suno_url, selected_song_id, jwt)
                song_id = sid
                if not suno_lyrics:
                    suno_lyrics = entry.get("lyrics", "")
                if not custom_title and job.title == "Videó" and entry.get("title"):
                    job.title = sanitize_filename(entry["title"])
                if cover_file is None and entry.get("image_url"):
                    dl_cover = tmp_dir / "suno_cover.jpeg"
                    download_remote_file(entry["image_url"], dl_cover)
                    if dl_cover.exists() and dl_cover.stat().st_size > 0:
                        cover_file = dl_cover
            except Exception:
                pass

        if cover_file is None:
            emb_cover = tmp_dir / "embedded_cover.jpg"
            if extract_embedded_cover(audio_file, emb_cover):
                cover_file = emb_cover

        if not song_id and probed["suno_id"]:
            song_id = str(probed["suno_id"])

        if cover_file is None and song_id:
            try:
                job.stage = "Suno borítókép letöltése..."
                meta = load_clip_meta(song_id, jwt=jwt)
                if isinstance(meta, dict) and not suno_lyrics:
                    md = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
                    suno_lyrics = str(md.get("prompt") or meta.get("prompt") or "").strip()
                img_url = (
                    (meta.get("image_large_url") or meta.get("image_url"))
                    if isinstance(meta, dict)
                    else f"https://cdn2.suno.ai/image_large_{song_id}.jpeg"
                )
                if img_url:
                    dl_cover = tmp_dir / "meta_cover.jpeg"
                    download_remote_file(str(img_url), dl_cover)
                    if dl_cover.exists() and dl_cover.stat().st_size > 0:
                        cover_file = dl_cover
            except Exception:
                pass

        if output_format == "mp3":
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("Az ffmpeg nincs telepítve a rendszeren.")
            out_mp3 = OUTPUT_DIR / f"{job.id}.mp3"
            final_title = custom_title or job.title
            job.title = sanitize_filename(final_title)
            job.stage = "MP3 hang készítése..."
            job.progress = 55
            meta_args = ["-id3v2_version", "3", "-metadata", f"title={job.title}"]
            if job.artist:
                meta_args.extend(["-metadata", f"artist={job.artist}"])
            cmd = [ffmpeg, "-y", "-i", str(audio_file)]
            if cover_file and cover_file.exists():
                cmd.extend(["-i", str(cover_file), "-map", "0:a", "-map", "1:v", "-c:v", "mjpeg", "-disposition:v", "attached_pic"])
            else:
                cmd.extend(["-vn"])
            cmd.extend([
                "-c:a", "libmp3lame",
                "-b:a", bitrate,
                *meta_args,
                str(out_mp3),
            ])
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if proc.returncode != 0 and cover_file is not None:
                # Retry plain MP3 without cover art if cover attachment failed
                fallback_cmd = [
                    ffmpeg, "-y", "-i", str(audio_file), "-vn",
                    "-c:a", "libmp3lame", "-b:a", bitrate,
                    *meta_args,
                    str(out_mp3),
                ]
                proc = subprocess.run(fallback_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if proc.returncode != 0 or not out_mp3.exists():
                raise RuntimeError("Az MP3 konvertálás sikertelen volt.")
            job.output_path = out_mp3
            job.mimetype = "audio/mpeg"
            job.output_format = "mp3"
            job.filename = f"{job.title}.mp3"
            job.size_bytes = out_mp3.stat().st_size
            job.progress = 100
            job.stage = "Kész! MP3 elmentve."
            job.status = "done"
            return

        if cover_file is None:
            fb_cover = tmp_dir / "fallback_cover.png"
            if generate_fallback_cover(fb_cover):
                cover_file = fb_cover
            else:
                raise RuntimeError("Nem sikerült borítóképet előállítani.")

        ass_path: Path | None = None
        if enable_subtitles:
            job.stage = "Szinkronizált felirat előkészítése..."
            job.progress = max(job.progress, 22)
            active_start_s, active_end_s = probe_audio_active_span(audio_file, duration)
            subtitle_lines = []
            has_explicit_ts = bool(
                re.search(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", lyrics_text)
                or "-->" in lyrics_text
            )
            if lyrics_text.strip() and has_explicit_ts:
                subtitle_lines = parse_lyrics_input(
                    lyrics_text,
                    total_duration=duration,
                    active_start_s=active_start_s,
                    active_end_s=active_end_s,
                    offset_s=subtitle_offset,
                )
            else:
                if song_id and (jwt or not lyrics_text.strip()):
                    aligned = load_aligned_lyrics(song_id, jwt=jwt)
                    if aligned:
                        subtitle_lines = shift_lines(
                            group_aligned_words(aligned), subtitle_offset
                        )
                if not subtitle_lines:
                    from aligner import align_lyrics_with_whisper

                    job.stage = "Hang alapú dalszöveg szinkronizálás (Whisper)..."
                    whisper_lines = align_lyrics_with_whisper(
                        audio_path=audio_file,
                        lyrics_text=lyrics_text,
                        tmp_dir=tmp_dir,
                        total_duration=duration,
                        active_start_s=active_start_s,
                        active_end_s=active_end_s,
                    )
                    if whisper_lines:
                        subtitle_lines = shift_lines(whisper_lines, subtitle_offset)
                if not subtitle_lines and lyrics_text.strip():
                    subtitle_lines = parse_lyrics_input(
                        lyrics_text,
                        total_duration=duration,
                        active_start_s=active_start_s,
                        active_end_s=active_end_s,
                        offset_s=subtitle_offset,
                    )
            if not subtitle_lines and suno_lyrics:
                subtitle_lines = parse_lyrics_input(
                    suno_lyrics,
                    total_duration=duration,
                    active_start_s=active_start_s,
                    active_end_s=active_end_s,
                    offset_s=subtitle_offset,
                )
            if not subtitle_lines and probed.get("lyrics"):
                subtitle_lines = parse_lyrics_input(
                    str(probed["lyrics"]),
                    total_duration=duration,
                    active_start_s=active_start_s,
                    active_end_s=active_end_s,
                    offset_s=subtitle_offset,
                )

            if subtitle_lines or enable_title_overlay:
                out_w, out_h = probe_cover_output_size(cover_file, aspect)
                t_col, t_out = ("&H00FFFFFF", "&HB0000000")
                if enable_title_overlay:
                    t_col, t_out = resolve_title_style_colors(title_style, cover_file)
                ass_content = build_ass_subtitles(
                    subtitle_lines,
                    mode=subtitle_mode,
                    subtitle_style=subtitle_style,
                    width=out_w,
                    height=out_h,
                    title=job.title if enable_title_overlay else "",
                    title_color=t_col,
                    title_outline_color=t_out,
                )
                ass_path = tmp_dir / "subs.ass"
                ass_path.write_text(ass_content, encoding="utf-8")

        if enable_title_overlay and not enable_subtitles and job.title:
            out_w, out_h = probe_cover_output_size(cover_file, aspect)
            t_col, t_out = resolve_title_style_colors(title_style, cover_file)
            ass_content = build_ass_subtitles(
                [],
                mode=subtitle_mode,
                subtitle_style=subtitle_style,
                width=out_w,
                height=out_h,
                title=job.title,
                title_color=t_col,
                title_outline_color=t_out,
            )
            ass_path = tmp_dir / "subs.ass"
            ass_path.write_text(ass_content, encoding="utf-8")

        out_mp4 = OUTPUT_DIR / f"{job.id}.mp4"
        job.filename = f"{sanitize_filename(job.title)}.mp4"
        job.mimetype = "video/mp4"
        if enable_subtitles and ass_path:
            job.stage = "Konvertálás MP4 videóvá felirattal..."
        elif enable_title_overlay and ass_path:
            job.stage = "Konvertálás MP4 videóvá címmel..."
        else:
            job.stage = "Konvertálás MP4 videóvá..."
        job.progress = 25
        convert_to_mp4(
            job,
            audio_file,
            cover_file,
            out_mp4,
            duration,
            aspect=aspect,
            bitrate=bitrate,
            ass_path=ass_path,
            subtitle_mode=subtitle_mode,
            christmas_frame=enable_christmas_frame,
            audio_codec=str(probed.get("audio_codec") or ""),
        )

        job.output_path = out_mp4
        job.size_bytes = out_mp4.stat().st_size
        job.progress = 100
        job.stage = "Kész! Csak a videó maradt meg."
        job.status = "done"

    except SunoError as exc:
        job.status = "error"
        job.error = str(exc)
        job.stage = "Suno hiba történt"
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        job.stage = "Hiba történt"
    finally:
        # Guarantee temporary audio + image files are completely removed
        shutil.rmtree(tmp_dir, ignore_errors=True)


app = Bottle()

SERVERLESS_PROXY_CHUNK_BYTES = 3_500_000


@app.hook("after_request")
def add_cors_headers() -> None:
    if request.path.startswith("/api/"):
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "Content-Type, Range")
        response.set_header(
            "Access-Control-Expose-Headers",
            "Content-Length, Content-Range, Accept-Ranges",
        )


@app.route("/api/<path:re:.*>", method="OPTIONS")
def api_cors_preflight(path: str) -> HTTPResponse:
    return HTTPResponse(status=204)


@app.get("/")
def index() -> Any:
    res = static_file("index.html", root=str(STATIC_DIR))
    res.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
    res.set_header("Pragma", "no-cache")
    return res


@app.get("/vendor/<filepath:path>")
def vendor_static(filepath: str) -> Any:
    return static_file(filepath, root=str(STATIC_DIR / "vendor"))


@app.get("/christmas-bg.jpg")
def christmas_bg() -> Any:
    return static_file("christmas-bg.jpg", root=str(STATIC_DIR), mimetype="image/jpeg")


@app.get("/api/capabilities")
def api_capabilities() -> dict[str, Any]:
    return {
        "server_ffmpeg": bool(shutil.which("ffmpeg")) and not IS_SERVERLESS,
        "suno_proxy": True,
        "serverless": IS_SERVERLESS,
        "max_proxy_chunk_bytes": SERVERLESS_PROXY_CHUNK_BYTES,
    }


@app.post("/api/suno/inspect")
def api_suno_inspect() -> dict[str, Any] | HTTPResponse:
    payload = request.json if isinstance(request.json, dict) else {}
    suno_url = str(payload.get("url") or request.forms.get("url") or "").strip()
    jwt = get_effective_suno_jwt(str(payload.get("jwt") or request.forms.get("jwt") or "").strip() or None)

    if not suno_url:
        response.status = 400
        return {"error": "Adj meg egy Suno linket vagy dal azonosítót."}

    try:
        songs = discover_suno_songs(suno_url, jwt=jwt, max_songs=25)
    except SunoError as exc:
        response.status = 400 if exc.code == "metadata" else 502
        return {"error": str(exc), "code": exc.code}
    except Exception as exc:
        response.status = 500
        return {"error": f"Suno lekérdezési hiba: {exc}"}

    public_songs = []
    for idx, s in enumerate(songs):
        cands = [
            {
                "url": c["url"],
                "delivery": c.get("delivery", ""),
                "content_type": c.get("content_type", ""),
            }
            for c in media_candidates(s["meta"])
            if is_allowed_cdn_url(c["url"])
        ]
        video_url = s["video_url"] if is_allowed_cdn_url(s["video_url"]) else ""
        lrc_text = ""
        has_synced_lyrics = False
        if idx == 0:
            aligned = load_aligned_lyrics(s["song_id"], jwt=jwt)
            if aligned:
                grouped = group_aligned_words(aligned)
                if grouped:
                    lrc_text = lines_to_lrc(grouped)
                    has_synced_lyrics = True

        public_songs.append(
            {
                "song_id": s["song_id"],
                "title": s["title"],
                "artist": s["artist"],
                "duration": s["duration"],
                "duration_label": s["duration_label"],
                "tags": s["tags"],
                "lyrics": s.get("lyrics", ""),
                "lrc": lrc_text,
                "has_synced_lyrics": has_synced_lyrics,
                "image_url": s["image_url"] if is_allowed_cdn_url(s["image_url"]) else "",
                "video_url": video_url,
                "media_urls": cands,
                "has_video": bool(video_url),
                "has_media": bool(cands),
            }
        )
    return {"songs": public_songs}


@app.post("/api/suno/lyrics")
def api_suno_lyrics() -> dict[str, Any] | HTTPResponse:
    payload = request.json if isinstance(request.json, dict) else {}
    song_id = str(payload.get("song_id") or request.forms.get("song_id") or "").strip()
    jwt = get_effective_suno_jwt(str(payload.get("jwt") or request.forms.get("jwt") or "").strip() or None)
    if not UUID_RE.fullmatch(song_id):
        response.status = 400
        return {"error": "Érvénytelen Suno dal azonosító."}

    lrc_text = ""
    has_synced = False
    aligned = load_aligned_lyrics(song_id, jwt=jwt)
    if aligned:
        grouped = group_aligned_words(aligned)
        if grouped:
            lrc_text = lines_to_lrc(grouped)
            has_synced = True

    plain_lyrics = ""
    meta = load_clip_meta(song_id, jwt=jwt)
    if isinstance(meta, dict):
        md = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        plain_lyrics = str(md.get("prompt") or meta.get("prompt") or "").strip()

    return {
        "song_id": song_id,
        "lyrics": plain_lyrics,
        "lrc": lrc_text,
        "has_synced_lyrics": has_synced,
    }


@app.post("/api/subtitles/timeline")
def api_subtitles_timeline() -> dict[str, Any]:
    payload = request.json if isinstance(request.json, dict) else {}
    song_id = str(payload.get("song_id") or "").strip()
    lyrics_text = str(payload.get("lyrics_text") or "").strip()
    jwt = get_effective_suno_jwt(str(payload.get("jwt") or "").strip() or None)
    try:
        offset_s = max(-30.0, min(30.0, float(payload.get("subtitle_offset") or 0.0)))
    except (ValueError, TypeError):
        offset_s = 0.0
    try:
        total_duration = max(1.0, float(payload.get("total_duration") or 180.0))
    except (ValueError, TypeError):
        total_duration = 180.0

    subtitle_lines = []
    has_explicit_ts = bool(
        re.search(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", lyrics_text)
        or "-->" in lyrics_text
    )
    if lyrics_text and has_explicit_ts:
        subtitle_lines = parse_lyrics_input(
            lyrics_text, total_duration=total_duration, offset_s=offset_s
        )
    else:
        if song_id and UUID_RE.fullmatch(song_id):
            aligned = load_aligned_lyrics(song_id, jwt=jwt)
            if aligned:
                subtitle_lines = shift_lines(group_aligned_words(aligned), offset_s)
        if not subtitle_lines and lyrics_text:
            subtitle_lines = parse_lyrics_input(
                lyrics_text, total_duration=total_duration, offset_s=offset_s
            )

    return {
        "lines": [
            {
                "start_s": round(line.start_s, 3),
                "end_s": round(line.end_s, 3),
                "words": [
                    {
                        "text": w.text,
                        "start_s": round(w.start_s, 3),
                        "end_s": round(w.end_s, 3),
                    }
                    for w in line.words
                ],
            }
            for line in subtitle_lines
        ]
    }


@app.post("/api/suno/rights")
def api_suno_rights() -> dict[str, Any] | HTTPResponse:
    payload = request.json if isinstance(request.json, dict) else {}
    song_id = str(payload.get("song_id") or request.forms.get("song_id") or "").strip()
    jwt = str(payload.get("jwt") or request.forms.get("jwt") or "").strip() or None
    if not UUID_RE.fullmatch(song_id):
        response.status = 400
        return {"error": "Érvénytelen Suno dal azonosító."}
    try:
        rights = fetch_rights(song_id, jwt=jwt)
        return {
            "key": rights["key"],
            "iv": rights["iv"],
            "glt": rights.get("glt"),
        }
    except SunoError as exc:
        response.status = 502
        return {"error": str(exc), "code": exc.code}


@app.get("/api/suno/cdn")
def api_suno_cdn() -> Any:
    target_url = (request.query.get("url") or "").strip()
    if not target_url or not is_allowed_cdn_url(target_url):
        response.status = 400
        return {"error": "Érvénytelen vagy nem engedélyezett CDN URL."}

    range_header = request.headers.get("Range")
    max_bytes = SERVERLESS_PROXY_CHUNK_BYTES + 262_144 if IS_SERVERLESS else None
    try:
        status, headers, body = proxy_cdn_fetch(
            target_url,
            range_header=range_header,
            max_bytes=max_bytes,
        )
    except SunoError as exc:
        if exc.code == "chunk_required":
            response.status = 413
            return {"error": "A fájl túl nagy egyetlen kéréshez, használj Range darabolást.", "code": "chunk_required"}
        response.status = 502
        return {"error": str(exc), "code": exc.code}
    except urllib.error.HTTPError as exc:
        response.status = exc.code
        return {"error": f"CDN hiba ({exc.code})"}
    except Exception as exc:
        response.status = 502
        return {"error": f"CDN proxy hiba: {exc}"}

    out_headers: dict[str, str] = {
        "Content-Type": headers.get("content-type", "application/octet-stream"),
        "Cache-Control": "public, max-age=3600",
    }
    for h_name in ("content-range", "accept-ranges", "content-length"):
        if h_name in headers:
            out_headers[h_name.title()] = headers[h_name]
    return HTTPResponse(body=body, status=status, headers=out_headers)


@app.post("/api/convert")
def api_convert() -> dict[str, Any] | HTTPResponse:
    if IS_SERVERLESS or not shutil.which("ffmpeg"):
        response.status = 501
        return {"error": "Szerveroldali ffmpeg nem elérhető; használd a böngészős módot."}

    suno_url = (request.forms.get("url") or "").strip()
    selected_song_id = (request.forms.get("song_id") or "").strip()
    jwt = (request.forms.get("jwt") or "").strip() or None
    custom_title = (request.forms.get("title") or "").strip()
    aspect = (request.forms.get("aspect") or "original").strip().lower()
    bitrate = (request.forms.get("bitrate") or "192k").strip().lower()
    output_format = (request.forms.get("output_format") or "mp4").strip().lower()
    prefer_direct_mp4 = (request.forms.get("prefer_direct_mp4") or "").strip() in ("1", "true", "on")
    enable_subtitles = (request.forms.get("enable_subtitles") or "").strip() in ("1", "true", "on")
    enable_title_overlay = (request.forms.get("enable_title_overlay") or "").strip() in ("1", "true", "on")
    title_style = (request.forms.get("title_style") or "auto").strip().lower()
    enable_christmas_frame = (request.forms.get("enable_christmas_frame") or "").strip() in ("1", "true", "on")
    subtitle_mode = (request.forms.get("subtitle_mode") or "karaoke").strip().lower()
    subtitle_style = (request.forms.get("subtitle_style") or "classic").strip().lower()
    lyrics_text = (request.forms.get("lyrics_text") or "").strip()
    try:
        subtitle_offset = max(-30.0, min(30.0, float(request.forms.get("subtitle_offset") or "0")))
    except ValueError:
        subtitle_offset = 0.0

    if aspect not in ALLOWED_ASPECTS:
        aspect = "original"
    if bitrate not in ALLOWED_BITRATES:
        bitrate = "192k"
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        output_format = "mp4"
    if subtitle_mode not in ALLOWED_SUBTITLE_MODES:
        subtitle_mode = "karaoke"
    if subtitle_style not in ALLOWED_SUBTITLE_STYLES:
        subtitle_style = "classic"
    if title_style not in ALLOWED_TITLE_STYLES:
        title_style = "auto"

    audio_upload = request.files.get("audio")
    image_upload = request.files.get("image")

    if not (audio_upload and audio_upload.filename) and not suno_url and not selected_song_id:
        response.status = 400
        return {"error": "Tölts fel egy hangfájlt (MP3/M4A/WEBM/WAV) vagy adj meg egy Suno linket."}

    if suno_url and not (is_allowed_suno_page_url(suno_url) or UUID_RE.fullmatch(suno_url)):
        response.status = 400
        return {"error": "Csak érvényes suno.com vagy suno.ai link adható meg."}

    if selected_song_id and not UUID_RE.fullmatch(selected_song_id):
        response.status = 400
        return {"error": "Érvénytelen Suno dal azonosító."}

    tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_mp4_"))
    audio_path: Path | None = None
    cover_path: Path | None = None
    title = sanitize_filename(custom_title) if custom_title else "Videó"

    try:
        if audio_upload and audio_upload.filename:
            orig_name = Path(audio_upload.filename)
            ext = orig_name.suffix.lower()
            if ext not in ALLOWED_AUDIO:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                response.status = 400
                return {"error": f"Nem támogatott hangformátum: {ext}"}
            if not custom_title:
                title = sanitize_filename(orig_name.stem)
            audio_path = tmp_dir / f"input{ext}"
            audio_upload.save(str(audio_path), overwrite=True)

        if image_upload and image_upload.filename:
            img_ext = Path(image_upload.filename).suffix.lower()
            if img_ext not in ALLOWED_IMAGE:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                response.status = 400
                return {"error": f"Nem támogatott képformátum: {img_ext}"}
            cover_path = tmp_dir / f"cover{img_ext}"
            image_upload.save(str(cover_path), overwrite=True)
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        response.status = 500
        return {"error": f"Feltöltési hiba: {exc}"}

    job_id = uuid.uuid4().hex[:12]
    job = Job(
        id=job_id,
        title=title,
        filename=f"{title}.{ 'm4a' if output_format == 'audio' else 'mp4' }",
        output_format=output_format,
    )
    with JOBS_LOCK:
        JOBS[job_id] = job

    t = threading.Thread(
        target=run_job,
        args=(job, tmp_dir, audio_path, cover_path, suno_url),
        kwargs={
            "selected_song_id": selected_song_id,
            "jwt": jwt,
            "custom_title": custom_title,
            "aspect": aspect,
            "bitrate": bitrate,
            "output_format": output_format,
            "prefer_direct_mp4": prefer_direct_mp4,
            "enable_subtitles": enable_subtitles,
            "enable_title_overlay": enable_title_overlay,
            "title_style": title_style,
            "enable_christmas_frame": enable_christmas_frame,
            "subtitle_mode": subtitle_mode,
            "subtitle_style": subtitle_style,
            "lyrics_text": lyrics_text,
            "subtitle_offset": subtitle_offset,
        },
        daemon=True,
    )
    t.start()

    return {"job_id": job_id}


def run_video_download_job(job: Job, url: str) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"szaby_vid_{job.id}_"))
    try:
        if is_allowed_suno_page_url(url):
            job.stage = "Suno videó keresése..."
            job.progress = 20
            songs = discover_suno_songs(url, jwt=get_effective_suno_jwt(None), max_songs=1)
            if songs:
                song = songs[0]
                sid = str(song.get("song_id") or "")
                video_candidates = []
                if song.get("video_url"):
                    video_candidates.append(str(song["video_url"]))
                if sid:
                    video_candidates.extend([
                        f"https://cdn1.suno.ai/{sid}.mp4",
                        f"https://cdn2.suno.ai/{sid}.mp4",
                    ])
                for v_url in video_candidates:
                    if not is_allowed_cdn_url(v_url):
                        continue
                    try:
                        job.stage = "Suno MP4 videó letöltése..."
                        job.progress = 55
                        req = urllib.request.Request(v_url, headers=DEFAULT_HEADERS)
                        with urllib.request.urlopen(req, timeout=60) as resp:
                            if resp.status == 200:
                                raw_title = str(song.get("title") or sid or f"suno_{job.id}")
                                safe_name = sanitize_filename(raw_title)
                                final_path = OUTPUT_DIR / f"{job.id}_{safe_name}.mp4"
                                with open(final_path, "wb") as f:
                                    shutil.copyfileobj(resp, f)
                                if final_path.stat().st_size > 1024:
                                    job.output_path = final_path
                                    job.filename = f"{safe_name}.mp4"
                                    job.title = raw_title
                                    job.output_format = "mp4"
                                    job.size_bytes = final_path.stat().st_size
                                    job.progress = 100
                                    job.stage = "Kész!"
                                    job.status = "done"
                                    return
                    except Exception:
                        continue

        job.stage = "Videó információk lekérése (yt-dlp)..."
        job.progress = 15
        out_tmpl = str(tmp_dir / "%(title).80s.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "-f",
            "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
            "--merge-output-format",
            "mp4",
            "-o",
            out_tmpl,
            url,
        ]
        job.stage = "Videó letöltése..."
        job.progress = 40
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300)
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Ismeretlen yt-dlp hiba").strip().splitlines()[-1]
            raise RuntimeError(f"Videó letöltési hiba: {err_msg}")

        mp4_files = sorted(tmp_dir.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
        if not mp4_files:
            any_files = [p for p in tmp_dir.iterdir() if p.is_file()]
            if not any_files:
                raise RuntimeError("Nem található letöltött videófájl.")
            downloaded = any_files[0]
        else:
            downloaded = mp4_files[0]

        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", downloaded.stem).strip("_") or f"video_{job.id}"
        final_path = OUTPUT_DIR / f"{job.id}_{safe_name}{downloaded.suffix}"
        shutil.move(str(downloaded), str(final_path))
        job.output_path = final_path
        job.filename = f"{safe_name}{downloaded.suffix}"
        job.title = downloaded.stem
        job.output_format = downloaded.suffix.lstrip(".").lower() or "mp4"
        job.size_bytes = final_path.stat().st_size
        job.progress = 100
        job.stage = "Kész!"
        job.status = "done"
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        job.stage = "Hiba történt"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/video/download")
def api_video_download() -> dict[str, Any] | HTTPResponse:
    data = request.json if request.json else {}
    url = str(data.get("url") or request.forms.get("url") or "").strip()
    if not url or not re.match(r"^https?://", url, re.IGNORECASE):
        response.status = 400
        return {"error": "Adj meg egy érvényes http:// vagy https:// videó linket!"}

    job_id = uuid.uuid4().hex[:12]
    job = Job(id=job_id, status="running", stage="Indítás...", progress=5)
    with JOBS_LOCK:
        JOBS[job_id] = job
    t = threading.Thread(target=run_video_download_job, args=(job, url), daemon=True)
    t.start()
    return {"job_id": job_id}


@app.get("/api/status/<job_id>")
def api_status(job_id: str) -> dict[str, Any] | HTTPResponse:
    if not JOB_ID_RE.fullmatch(job_id):
        response.status = 400
        return {"error": "Érvénytelen feladat azonosító."}
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        response.status = 404
        return {"error": "Ismeretlen feladat."}
    return {
        "id": job.id,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress,
        "title": job.title,
        "artist": job.artist,
        "filename": job.filename,
        "output_format": job.output_format,
        "size_mb": round(job.size_bytes / (1024 * 1024), 2) if job.size_bytes else 0,
        "error": job.error,
        "download_url": f"/download/{job.id}" if job.status == "done" else "",
        "preview_url": f"/preview/{job.id}" if job.status == "done" else "",
    }


@app.get("/preview/<job_id>")
def preview_video(job_id: str) -> Any:
    if not JOB_ID_RE.fullmatch(job_id):
        response.status = 400
        return "Érvénytelen azonosító."
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job or job.status != "done" or not job.output_path or not job.output_path.exists():
        response.status = 404
        return "A fájl nem található."
    return static_file(job.output_path.name, root=str(OUTPUT_DIR), mimetype=job.mimetype)


@app.get("/download/<job_id>")
def download_video(job_id: str) -> Any:
    if not JOB_ID_RE.fullmatch(job_id):
        response.status = 400
        return "Érvénytelen azonosító."
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.status != "done" or not job.output_path or not job.output_path.exists():
            response.status = 404
            return "A fájl nem található."
        if job.downloaded_at is None:
            job.downloaded_at = time.time()
    return static_file(
        job.output_path.name,
        root=str(OUTPUT_DIR),
        mimetype=job.mimetype,
        download=job.filename or job.output_path.name,
    )


@app.delete("/api/job/<job_id>")
def delete_job(job_id: str) -> dict[str, str] | HTTPResponse:
    if not JOB_ID_RE.fullmatch(job_id):
        response.status = 400
        return {"error": "Érvénytelen feladat azonosító."}
    with JOBS_LOCK:
        job = JOBS.pop(job_id, None)
    if not job:
        response.status = 404
        return {"error": "Ismeretlen feladat."}
    if job.output_path and job.output_path.exists():
        job.output_path.unlink(missing_ok=True)
    return {"status": "deleted"}


if __name__ == "__main__":
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server

    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    start_cleanup_loop()
    port = int(os.environ.get("PORT", "8080"))
    server = make_server("127.0.0.1", port, app, server_class=ThreadingWSGIServer)
    print(f"Szaby MP4 Stúdió fut: http://127.0.0.1:{port}")
    server.serve_forever()
