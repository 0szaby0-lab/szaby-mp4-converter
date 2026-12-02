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

from suno_client import (
    DEFAULT_HEADERS,
    SunoError,
    UUID_RE,
    discover_suno_songs,
    download_suno_audio,
    fetch_rights,
    is_allowed_cdn_url,
    is_allowed_suno_page_url,
    load_clip_meta,
    media_candidates,
    proxy_cdn_fetch,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
IS_SERVERLESS = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
OUTPUT_DIR = (
    Path(tempfile.gettempdir()) / "szaby_mp4_output"
    if IS_SERVERLESS
    else BASE_DIR / "output"
)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_AUDIO = {".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac", ".webm", ".opus"}
ALLOWED_IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_ASPECTS = {"original", "square", "landscape", "portrait"}
ALLOWED_BITRATES = {"192k", "256k", "320k"}
ALLOWED_OUTPUT_FORMATS = {"mp4", "audio"}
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
    with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
            total += len(chunk)
    return total


def probe_audio_metadata(audio_path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "duration": None,
        "suno_id": None,
        "title": "",
        "artist": "",
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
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


def build_video_filter_args(aspect: str) -> list[str]:
    if aspect in ASPECT_DIMENSIONS:
        width, height = ASPECT_DIMENSIONS[aspect]
        filter_complex = (
            f"[0:v]format=yuv420p,split=2[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur=25:4[b];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
        )
        return ["-filter_complex", filter_complex, "-map", "[v]", "-map", "1:a"]

    # "original": keep aspect ratio, even dimensions, cap oversized images at 1920px
    vf = (
        "scale='min(1920,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"
    )
    return ["-vf", vf]


def convert_to_mp4(
    job: Job,
    audio_path: Path,
    cover_path: Path,
    mp4_path: Path,
    duration: float | None,
    *,
    aspect: str = "original",
    bitrate: str = "192k",
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Az ffmpeg nincs telepítve a rendszeren.")

    filter_args = build_video_filter_args(aspect)
    cmd = [
        ffmpeg,
        "-y",
        "-loop",
        "1",
        "-framerate",
        "1",
        "-i",
        str(cover_path),
        "-i",
        str(audio_path),
        *filter_args,
        "-c:v",
        "libx264",
        "-tune",
        "stillimage",
        "-preset",
        "medium",
        "-c:a",
        "aac",
        "-b:a",
        bitrate,
        "-movflags",
        "+faststart",
        *(["-t", f"{duration:.3f}"] if duration else ["-shortest"]),
        "-progress",
        "pipe:1",
        "-nostats",
        str(mp4_path),
    ]

    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    ) as proc:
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
        stderr_out = proc.stderr.read() if proc.stderr else ""
        code = proc.wait()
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
) -> None:
    try:
        cleanup_old_jobs()
        suno_entry: dict[str, Any] | None = None
        suno_meta: dict[str, Any] | None = None
        song_id = ""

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

            # Optional direct MP4 fast path (only if requested, MP4 output, original aspect, no custom cover)
            video_url = suno_entry.get("video_url", "")
            if (
                prefer_direct_mp4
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

        # Cover resolution chain: uploaded image -> Suno URL -> embedded audio art -> probed Suno ID -> fallback
        if cover_file is None and (suno_url or selected_song_id):
            try:
                job.stage = "Borítókép lekérése Suno linkből..."
                sid, _, entry = _resolve_suno_song(suno_url, selected_song_id, jwt)
                if not custom_title and job.title == "Videó" and entry.get("title"):
                    job.title = sanitize_filename(entry["title"])
                if entry.get("image_url"):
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

        if cover_file is None and probed["suno_id"]:
            try:
                job.stage = "Suno borítókép letöltése..."
                probed_id = str(probed["suno_id"])
                meta = load_clip_meta(probed_id, jwt=jwt)
                img_url = (
                    (meta.get("image_large_url") or meta.get("image_url"))
                    if isinstance(meta, dict)
                    else f"https://cdn2.suno.ai/image_large_{probed_id}.jpeg"
                )
                if img_url:
                    dl_cover = tmp_dir / "meta_cover.jpeg"
                    download_remote_file(str(img_url), dl_cover)
                    if dl_cover.exists() and dl_cover.stat().st_size > 0:
                        cover_file = dl_cover
            except Exception:
                pass

        if cover_file is None:
            fb_cover = tmp_dir / "fallback_cover.png"
            if generate_fallback_cover(fb_cover):
                cover_file = fb_cover
            else:
                raise RuntimeError("Nem sikerült borítóképet előállítani.")

        out_mp4 = OUTPUT_DIR / f"{job.id}.mp4"
        job.filename = f"{sanitize_filename(job.title)}.mp4"
        job.mimetype = "video/mp4"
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
    return static_file("index.html", root=str(STATIC_DIR))


@app.get("/vendor/<filepath:path>")
def vendor_static(filepath: str) -> Any:
    return static_file(filepath, root=str(STATIC_DIR / "vendor"))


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
    jwt = str(payload.get("jwt") or request.forms.get("jwt") or "").strip() or None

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
    for s in songs:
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
        public_songs.append(
            {
                "song_id": s["song_id"],
                "title": s["title"],
                "artist": s["artist"],
                "duration": s["duration"],
                "duration_label": s["duration_label"],
                "tags": s["tags"],
                "image_url": s["image_url"] if is_allowed_cdn_url(s["image_url"]) else "",
                "video_url": video_url,
                "media_urls": cands,
                "has_video": bool(video_url),
                "has_media": bool(cands),
            }
        )
    return {"songs": public_songs}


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

    if aspect not in ALLOWED_ASPECTS:
        aspect = "original"
    if bitrate not in ALLOWED_BITRATES:
        bitrate = "192k"
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        output_format = "mp4"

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
        },
        daemon=True,
    )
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
