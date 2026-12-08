#!/usr/bin/env python3
"""Offline regression tests for suno_client.py and app.py (synthetic data only)."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as converter_app
import subtitles
import suno_client


def _gcm_encrypt(key: bytes, nonce: bytes, aad: bytes, plaintext: bytes) -> bytes:
    """Helper using libcrypto to produce synthetic AES-256-GCM test vectors."""
    backend = suno_client._get_crypto_backend()
    lib = backend._lib
    lib.EVP_EncryptInit_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.EVP_EncryptUpdate.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    lib.EVP_EncryptFinal_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
    ]
    ctx = lib.EVP_CIPHER_CTX_new()
    assert ctx
    try:
        assert lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) == 1
        assert lib.EVP_CIPHER_CTX_ctrl(ctx, 0x9, len(nonce), None) == 1
        assert lib.EVP_EncryptInit_ex(ctx, None, None, key, nonce) == 1
        outlen = ctypes.c_int()
        if aad:
            assert lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(outlen), aad, len(aad)) == 1
        buf = ctypes.create_string_buffer(len(plaintext) + 16)
        assert lib.EVP_EncryptUpdate(ctx, buf, ctypes.byref(outlen), plaintext, len(plaintext)) == 1
        written = outlen.value
        fin = ctypes.create_string_buffer(16)
        assert lib.EVP_EncryptFinal_ex(ctx, fin, ctypes.byref(outlen)) == 1
        tag = ctypes.create_string_buffer(16)
        assert lib.EVP_CIPHER_CTX_ctrl(ctx, 0x10, 16, tag) == 1
        return buf.raw[:written] + fin.raw[: outlen.value] + tag.raw
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _ctr_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-CTR is symmetric with CTR decryption."""
    return suno_client.aes_ctr_decrypt(key, iv, plaintext)


class SunoClientTests(unittest.TestCase):
    def test_cdn_allowlist(self) -> None:
        for allowed in (
            "https://cdn1.suno.ai/test.m4a",
            "https://cdn2.suno.ai/image_large_123.jpeg",
            "https://cdn-o.suno.com/test.mp4",
            "https://audio.suno.ai/test.webm",
            "https://d2lwuy8qc234o3.cloudfront.net/test.m4a",
            "https://new-distribution.cloudfront.net/test.m4a",
        ):
            self.assertTrue(suno_client.is_allowed_cdn_url(allowed), allowed)

        for blocked in (
            "http://cdn1.suno.ai/test.m4a",
            "https://evil.invalid/test.m4a",
            "https://cdn1.suno.ai.evil.invalid/test.m4a",
            "https://cdn1.suno.ai@evil.invalid/test.m4a",
            "file:///tmp/test.m4a",
            "https://suno.com/test.m4a",
            "https://cloudfront.net/test.m4a",
            "https://suno.ai/test.m4a",
        ):
            self.assertFalse(suno_client.is_allowed_cdn_url(blocked), blocked)

    def test_page_url_allowlist(self) -> None:
        self.assertTrue(suno_client.is_allowed_suno_page_url("https://suno.com/song/123"))
        self.assertTrue(suno_client.is_allowed_suno_page_url("https://suno.com/s/abc"))
        self.assertFalse(suno_client.is_allowed_suno_page_url("http://127.0.0.1:8080/"))
        self.assertFalse(suno_client.is_allowed_suno_page_url("https://suno.com.evil.invalid/"))

    def test_media_candidates_preference(self) -> None:
        meta = {
            "media_urls": [
                {"content_type": "m4a-opus", "delivery": "streaming", "url": "https://cdn1.suno.ai/stream"},
                {"content_type": "webm-opus", "delivery": "progressive", "url": "https://cdn1.suno.ai/prog.webm"},
            ],
            "audio_url": "https://cdn1.suno.ai/legacy.mp3",
        }
        cands = suno_client.media_candidates(meta)
        self.assertEqual(cands[0]["url"], "https://cdn1.suno.ai/prog.webm")
        self.assertEqual(cands[1]["url"], "https://cdn1.suno.ai/stream")
        self.assertEqual(cands[2]["url"], "https://cdn1.suno.ai/legacy.mp3")

    def test_encrypted_and_plain_audio_downloads(self) -> None:
        song_id = "11111111-2222-3333-4444-555555555555"
        for fmt, plain in (
            ("m4a-opus", b"\x00\x00\x00\x14ftypisom\x00\x00\x02\x00"),
            ("webm-opus", b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01"),
        ):
            for encrypted in (False, True):
                for session in (None, "synthetic-session-jwt"):
                    token = session or "synthetic-guest-token"
                    key = bytes([7] * 16)
                    iv = bytes([8] * 16)
                    payload = _ctr_encrypt(key, iv, plain) if encrypted else plain
                    kek = hashlib.sha256(token.encode("utf-8")).digest()

                    def wrap(raw: bytes) -> str:
                        nonce = os.urandom(12)
                        wrapped = nonce + _gcm_encrypt(kek, nonce, song_id.encode("utf-8"), raw)
                        return base64.b64encode(wrapped).decode("ascii")

                    rights = {"key": wrap(key), "iv": wrap(iv)}
                    if not session:
                        rights["glt"] = token

                    meta = {
                        "title": "Test Song",
                        "media_urls": [
                            {
                                "content_type": fmt,
                                "delivery": "progressive",
                                "url": "https://cdn1.suno.ai/test-audio",
                            }
                        ],
                    }

                    with (
                        mock.patch.object(suno_client, "_http_get", return_value=(payload, "https://cdn1.suno.ai/test-audio")),
                        mock.patch.object(suno_client, "_http_post_json", return_value=rights) as mock_rights,
                    ):
                        audio_bytes, ext = suno_client.download_suno_audio(meta, song_id, jwt=session)
                        expected_ext = "webm" if "webm" in fmt else "m4a"
                        self.assertEqual(ext, expected_ext)
                        self.assertEqual(audio_bytes, plain)
                        self.assertEqual(mock_rights.call_count, 1 if encrypted else 0)

    def test_error_classification(self) -> None:
        song_id = "11111111-2222-3333-4444-555555555555"
        meta = {
            "media_urls": [{"content_type": "future", "delivery": "streaming", "url": "https://cdn1.suno.ai/a"}]
        }
        with mock.patch.object(suno_client, "_http_get", return_value=(b"\x01\x02\x03\x04", "https://cdn1.suno.ai/a")):
            with mock.patch.object(
                suno_client,
                "_http_post_json",
                return_value={"key": "AA==", "iv": "AA=="},
            ):
                with self.assertRaises(suno_client.SunoError) as ctx:
                    suno_client.download_suno_audio(meta, song_id)
                self.assertEqual(ctx.exception.code, "decrypt")


class ConverterPipelineTests(unittest.TestCase):
    def test_ffmpeg_conversion_presets(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_test_"))
        try:
            audio_path = tmp_dir / "tone.wav"
            cover_path = tmp_dir / "cover.png"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    str(audio_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=#7c5cff:s=501x501:d=1",
                    "-frames:v",
                    "1",
                    str(cover_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            probed = converter_app.probe_audio_metadata(audio_path)
            self.assertIsNotNone(probed["duration"])

            for aspect in ("original", "square", "landscape", "portrait"):
                out_mp4 = tmp_dir / f"out_{aspect}.mp4"
                job = converter_app.Job(id=f"test{aspect[:6]}")
                converter_app.convert_to_mp4(
                    job,
                    audio_path,
                    cover_path,
                    out_mp4,
                    probed["duration"],
                    aspect=aspect,
                    bitrate="192k",
                )
                self.assertTrue(out_mp4.exists())
                self.assertGreater(out_mp4.stat().st_size, 1000)

            long_wav = tmp_dir / "long_tone.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=6.5", str(long_wav)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            long_mp4 = tmp_dir / "out_long_portrait.mp4"
            long_job = converter_app.Job(id="testlong0001")
            converter_app.convert_to_mp4(
                long_job,
                long_wav,
                cover_path,
                long_mp4,
                6.5,
                aspect="portrait",
                bitrate="192k",
            )
            self.assertTrue(long_mp4.exists())
            self.assertFalse((tmp_dir / f"{long_job.id}_chunk.mp4").exists())
            info_proc = subprocess.run(
                ["ffmpeg", "-i", str(long_mp4)],
                capture_output=True,
                text=True,
            )
            self.assertIn("10 fps", info_proc.stderr)
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_mp3_output_with_cover(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_mp3_"))
        job_dir = Path(tempfile.mkdtemp(prefix="szaby_mp3_work_"))
        out_path: Path | None = None
        try:
            audio_path = tmp_dir / "tone.wav"
            cover_path = tmp_dir / "cover.png"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=44100:duration=1",
                    str(audio_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            converter_app.generate_fallback_cover(cover_path)
            job = converter_app.Job(id="testmp300001")
            converter_app.run_job(
                job,
                job_dir,
                audio_path,
                cover_path,
                "",
                custom_title="Teszt Zene",
                bitrate="192k",
                output_format="mp3",
            )
            self.assertEqual(job.status, "done")
            self.assertEqual(job.output_format, "mp3")
            self.assertEqual(job.filename, "Teszt Zene.mp3")
            self.assertIsNotNone(job.output_path)
            out_path = job.output_path
            self.assertTrue(out_path.exists())
            self.assertGreater(out_path.stat().st_size, 1000)
        finally:
            import shutil

            if out_path and out_path.exists():
                out_path.unlink(missing_ok=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_christmas_frame_mp4_output(self) -> None:
        args = converter_app.build_video_filter_args("square", christmas_frame=True)
        self.assertIn("drawbox", " ".join(args))
        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_xmas_"))
        job_dir = Path(tempfile.mkdtemp(prefix="szaby_xmas_work_"))
        out_path: Path | None = None
        try:
            audio_path = tmp_dir / "tone.wav"
            cover_path = tmp_dir / "cover.png"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=44100:duration=1",
                    str(audio_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            converter_app.generate_fallback_cover(cover_path)
            job = converter_app.Job(id="testxmas0001")
            converter_app.run_job(
                job,
                job_dir,
                audio_path,
                cover_path,
                "",
                custom_title="Karacsonyi Teszt",
                aspect="square",
                enable_christmas_frame=True,
            )
            self.assertEqual(job.status, "done")
            out_path = job.output_path
            self.assertIsNotNone(out_path)
            assert out_path is not None
            self.assertTrue(out_path.exists())
            self.assertGreater(out_path.stat().st_size, 1000)
        finally:
            import shutil

            if out_path and out_path.exists():
                out_path.unlink(missing_ok=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.rmtree(job_dir, ignore_errors=True)


class BottleRoutesTests(unittest.TestCase):
    def _wsgi_call(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        content_type: str = "",
        query_string: str = "",
    ) -> tuple[str, dict[str, str], bytes]:
        captured: dict[str, Any] = {}
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query_string,
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "8080",
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(body),
            "CONTENT_LENGTH": str(len(body)),
        }
        if content_type:
            environ["CONTENT_TYPE"] = content_type

        def start_response(status: str, headers: list[tuple[str, str]], exc_info=None):
            captured["status"] = status
            captured["headers"] = {k.lower(): v for k, v in headers}

        chunks = converter_app.app(environ, start_response)
        data = b"".join(chunks)
        if hasattr(chunks, "close"):
            chunks.close()
        return captured["status"], captured["headers"], data

    def test_index_and_validation_endpoints(self) -> None:
        status, _, html_bytes = self._wsgi_call("GET", "/")
        self.assertTrue(status.startswith("200"))
        self.assertIn("Készítette: <strong>Szaby</strong>".encode("utf-8"), html_bytes)

        status, headers, bg_bytes = self._wsgi_call("GET", "/christmas-bg.jpg")
        self.assertTrue(status.startswith("200"))
        self.assertGreater(len(bg_bytes), 10000)
        self.assertIn("image/jpeg", headers.get("content-type", ""))

        status, _, vendor_bytes = self._wsgi_call("GET", "/vendor/ffmpeg/index.js")
        self.assertTrue(status.startswith("200"))
        self.assertIn(b"classes.js", vendor_bytes)

        status, _, mux_bytes = self._wsgi_call("GET", "/vendor/mp4-muxer.mjs")
        self.assertTrue(status.startswith("200"))
        self.assertIn(b"ArrayBufferTarget", mux_bytes)

        status, headers, cap_bytes = self._wsgi_call("GET", "/api/capabilities")
        self.assertTrue(status.startswith("200"))
        self.assertEqual(headers.get("access-control-allow-origin"), "*")
        cap = json.loads(cap_bytes.decode("utf-8"))
        self.assertTrue(cap["suno_proxy"])

        status, _, resp = self._wsgi_call(
            "POST",
            "/api/suno/inspect",
            json.dumps({"url": "http://127.0.0.1:8080/evil"}).encode("utf-8"),
            "application/json",
        )
        self.assertTrue(status.startswith("400"))
        self.assertIn("error", json.loads(resp.decode("utf-8")))

        status, _, resp = self._wsgi_call(
            "POST",
            "/api/suno/rights",
            json.dumps({"song_id": "bad-id"}).encode("utf-8"),
            "application/json",
        )
        self.assertTrue(status.startswith("400"))

        status, _, _ = self._wsgi_call(
            "GET",
            "/api/suno/cdn",
            query_string="url=https%3A%2F%2Fevil.invalid%2Ftest.m4a",
        )
        self.assertTrue(status.startswith("400"))

        with mock.patch.object(
            converter_app,
            "proxy_cdn_fetch",
            return_value=(206, {"content-type": "audio/mp4", "content-range": "bytes 0-3/10"}, b"ftyp"),
        ):
            status, headers, body = self._wsgi_call(
                "GET",
                "/api/suno/cdn",
                query_string="url=https%3A%2F%2Fcdn1.suno.ai%2Ftest.m4a",
            )
            self.assertTrue(status.startswith("206"))
            self.assertEqual(body, b"ftyp")
            self.assertEqual(headers.get("content-range"), "bytes 0-3/10")

        status, _, _ = self._wsgi_call("GET", "/api/status/invalid-id")
        self.assertTrue(status.startswith("400"))

        status, _, _ = self._wsgi_call("GET", "/api/status/abcdef012345")
        self.assertTrue(status.startswith("404"))

        status, _, _ = self._wsgi_call(
            "POST",
            "/api/suno/lyrics",
            json.dumps({"song_id": "invalid-id"}).encode("utf-8"),
            "application/json",
        )
        self.assertTrue(status.startswith("400"))

        with (
            mock.patch.object(
                converter_app,
                "load_aligned_lyrics",
                return_value=[
                    {"word": "Száll", "start_s": 0.2, "end_s": 0.6},
                    {"word": "a", "start_s": 0.6, "end_s": 0.8},
                    {"word": "dal", "start_s": 0.8, "end_s": 1.3},
                ],
            ),
            mock.patch.object(
                converter_app,
                "load_clip_meta",
                return_value={"metadata": {"prompt": "Száll a dal"}},
            ),
        ):
            status, _, lyr_body = self._wsgi_call(
                "POST",
                "/api/suno/lyrics",
                json.dumps({"song_id": "11111111-2222-3333-4444-555555555555"}).encode("utf-8"),
                "application/json",
            )
            self.assertTrue(status.startswith("200"))
            lyr_json = json.loads(lyr_body.decode("utf-8"))
            self.assertTrue(lyr_json["has_synced_lyrics"])
            self.assertIn("<00:00.20>Száll", lyr_json["lrc"])


class SubtitlesTests(unittest.TestCase):
    def test_aligned_words_grouping_and_lrc_roundtrip(self) -> None:
        raw = [
            {"word": "[Verse 1]\n", "start_s": 0.1, "end_s": 0.2},
            {"word": "Hard", "start_s": 0.8, "end_s": 1.2},
            {"word": "-luck", "start_s": 1.2, "end_s": 1.5},
            {"word": "town\n", "start_s": 1.5, "end_s": 2.0},
            {"word": "Singing", "start_s": 3.5, "end_s": 4.0},
            {"word": "loud", "start_s": 4.0, "end_s": 4.5},
        ]
        grouped = subtitles.group_aligned_words(raw)
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0].plain_text, "Hard-luck town")
        self.assertEqual(grouped[1].plain_text, "Singing loud")

        lrc = subtitles.lines_to_lrc(grouped)
        reparsed = subtitles.parse_lyrics_input(lrc, total_duration=10.0)
        self.assertEqual(len(reparsed), 2)
        self.assertEqual(reparsed[0].words[0].text, "Hard-luck")

    def test_bracket_tag_blocking_everywhere(self) -> None:
        raw = [
            {"word": "[Chorus]\n", "start_s": 0.1, "end_s": 0.2},
            {"word": "[Pre-", "start_s": 0.2, "end_s": 0.3},
            {"word": "Hook]", "start_s": 0.3, "end_s": 0.4},
            {"word": "[Melodic] ", "start_s": 0.4, "end_s": 0.5},
            {"word": "Száll ", "start_s": 0.5, "end_s": 0.8},
            {"word": "a ", "start_s": 0.8, "end_s": 1.0},
            {"word": "dal\n", "start_s": 1.0, "end_s": 1.4},
            {"word": "[Bridge, softly] ", "start_s": 1.5, "end_s": 1.6},
            {"word": "Ünnep ", "start_s": 1.6, "end_s": 2.0},
            {"word": "van", "start_s": 2.0, "end_s": 2.4},
        ]
        grouped = subtitles.group_aligned_words(raw)
        self.assertEqual([ln.plain_text for ln in grouped], ["Száll a dal", "Ünnep van"])

        lrc_with_tags = (
            "[00:01.00] [Chorus]\n"
            "[00:02.00] <00:02.00>[Chorus] <00:02.20>Száll <00:02.50>a <00:02.80>dal\n"
            "[00:05.00] [Outro] Ünnep van [Fade Out]\n"
        )
        parsed_lrc = subtitles.parse_lyrics_input(lrc_with_tags, total_duration=10.0)
        self.assertEqual([ln.plain_text for ln in parsed_lrc], ["Száll a dal", "Ünnep van"])

        plain_inline = "[Chorus] Száll a dal\n[Pre-Hook]\nÜnnep van [Echo]"
        parsed_plain = subtitles.parse_lyrics_input(plain_inline, total_duration=10.0)
        self.assertEqual([ln.plain_text for ln in parsed_plain], ["Száll a dal", "Ünnep van"])

    def test_srt_and_plain_lyrics_parsing(self) -> None:
        srt = "1\n00:00:01,000 --> 00:00:03,000\nElső sor\n\n2\n00:00:03,500 --> 00:00:05,500\nMásodik sor\n"
        parsed_srt = subtitles.parse_lyrics_input(srt)
        self.assertEqual(len(parsed_srt), 2)
        self.assertAlmostEqual(parsed_srt[0].start_s, 1.0, places=2)

        plain = (
            "**[Bevezető – beszélve, kacéran]**\n"
            "Jaj, anyám, mit csináljak?\n\n"
            "**[Instrumentális rész – erős szaxofon és hegedű]**\n"
            "[Hajrááá! Ihaj! Csuhajja!]\n"
            "**[Outro – nevetve, beszélve]**\n"
            "Hajrá, muzsikusok!"
        )
        parsed_plain = subtitles.parse_lyrics_input(plain, total_duration=40.0, offset_s=2.0)
        texts = [ln.plain_text for ln in parsed_plain]
        self.assertEqual(
            texts,
            ["Jaj, anyám, mit csináljak?", "Hajrááá! Ihaj! Csuhajja!", "Hajrá, muzsikusok!"],
        )
        # Instrumental gap should create a visible pause between line 0 and line 1
        self.assertGreater(parsed_plain[1].start_s - parsed_plain[0].end_s, 8.0)
        self.assertGreaterEqual(parsed_plain[0].start_s, 2.0)
        # Words in a long line should finish before the end pause instead of lagging
        long_lrc = subtitles.parse_lyrics_input("[00:01.00] Rövid sor\n[00:07.00] Második sor", total_duration=12.0)
        self.assertLess(long_lrc[0].words[-1].end_s, 5.5)

    def test_vocal_band_active_span_detection(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_span_"))
        try:
            audio_path = tmp_dir / "intro_vocal_outro.wav"
            # 2s silence intro + 4s 600Hz vocal-band tone + 2s silence outro = 8s
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=16000:cl=mono:d=2",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=600:sample_rate=16000:duration=4",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=16000:cl=mono:d=2",
                    "-filter_complex",
                    "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
                    "-map",
                    "[a]",
                    str(audio_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            start_s, end_s = converter_app.probe_audio_active_span(audio_path, 8.0)
            self.assertIsNotNone(start_s)
            self.assertIsNotNone(end_s)
            assert start_s is not None and end_s is not None
            self.assertGreaterEqual(start_s, 1.5)
            self.assertLessEqual(start_s, 2.6)
            self.assertLessEqual(end_s, 7.2)
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_ffmpeg_subtitle_burn_modes(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_sub_"))
        try:
            audio_path = tmp_dir / "tone.wav"
            cover_path = tmp_dir / "cover.png"
            subprocess.run(
                ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", str(audio_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=#131722:s=720x720:d=1", "-frames:v", "1", str(cover_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            lines = subtitles.parse_lyrics_input(
                "[00:00.10] <00:00.10>Árvíztűrő <00:00.50>tükörfúrógép <00:01.00>szól",
                total_duration=2.0,
            )
            for mode, aspect in (("typewriter", "original"), ("karaoke", "square"), ("line", "portrait")):
                w, h = converter_app.probe_cover_output_size(cover_path, aspect)
                ass_path = tmp_dir / f"{mode}.ass"
                ass_path.write_text(
                    subtitles.build_ass_subtitles(lines, mode=mode, width=w, height=h),
                    encoding="utf-8",
                )
                out_mp4 = tmp_dir / f"sub_{mode}.mp4"
                job = converter_app.Job(id=f"sub{mode[:5]}")
                converter_app.convert_to_mp4(
                    job,
                    audio_path,
                    cover_path,
                    out_mp4,
                    2.0,
                    aspect=aspect,
                    bitrate="192k",
                    ass_path=ass_path,
                    subtitle_mode=mode,
                )
                self.assertTrue(out_mp4.exists())
                self.assertGreater(out_mp4.stat().st_size, 2000)

            for style_name in subtitles.SUBTITLE_STYLE_THEMES:
                ass_txt = subtitles.build_ass_subtitles(
                    lines, mode="karaoke", subtitle_style=style_name, width=720, height=1280
                )
                self.assertIn("Dialogue:", ass_txt)

            for t_style in converter_app.ALLOWED_TITLE_STYLES:
                fill, outline = converter_app.resolve_title_style_colors(t_style, cover_path)
                self.assertTrue(fill.startswith("&H"))
                self.assertTrue(outline.startswith("&H"))
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)


class AlignerTests(unittest.TestCase):
    def test_parse_whisper_json_and_fuzzy_align(self) -> None:
        from aligner import align_clean_lyrics_to_whisper, parse_whisper_json

        tmp_dir = Path(tempfile.mkdtemp(prefix="szaby_align_"))
        try:
            json_path = tmp_dir / "sample.json"
            json_path.write_text(
                '{"transcription": ['
                '{"offsets": {"from": 15200, "to": 18400}, "text": " Jaj anyam mit csinaljak"},'
                '{"offsets": {"from": 22000, "to": 26500}, "text": " Hajra muzsikusok"}'
                "]}",
                encoding="utf-8",
            )
            segs = parse_whisper_json(json_path)
            self.assertEqual(len(segs), 2)
            self.assertAlmostEqual(segs[0][0], 15.2, places=2)

            lyrics = (
                "**[Bevezető – beszélve, kacéran]**\n\n"
                "Jaj, anyám, mit csináljak?\n"
                "Akármerre járok, utánam néznek a fiúk!\n"
                "Hajrá, muzsikusok!\n"
            )
            lines = align_clean_lyrics_to_whisper(
                lyrics_text=lyrics,
                whisper_segments=segs,
                total_duration=40.0,
                active_start_s=10.0,
                active_end_s=35.0,
            )
            self.assertEqual(len(lines), 3)
            self.assertAlmostEqual(lines[0].start_s, 15.2, places=2)
            self.assertGreater(lines[1].start_s, lines[0].end_s - 0.01)
            self.assertLess(lines[1].end_s, lines[2].start_s + 0.01)
            self.assertAlmostEqual(lines[2].start_s, 22.0, places=2)
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
