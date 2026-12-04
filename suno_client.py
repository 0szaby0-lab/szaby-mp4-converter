#!/usr/bin/env python3
"""Suno discovery, metadata API, secure CDN fetching, and playback audio decryption."""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False

try:
    from curl_cffi import requests as _curl_requests

    _HAS_CURL_CFFI = True
except ImportError:
    _HAS_CURL_CFFI = False

META_APIS = ("https://studio-api.prod.suno.com", "https://suno.com/a")
UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
SONG_PATH_RE = re.compile(
    r"/song/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Referer": "https://suno.com/",
    "Origin": "https://suno.com",
}


class SunoError(RuntimeError):
    """Categorized Suno processing error matching suno-downloader error codes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def is_allowed_suno_page_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(raw_url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("https", "http") or parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    return (
        host == "suno.com"
        or host.endswith(".suno.com")
        or host == "suno.ai"
        or host.endswith(".suno.ai")
    )


def is_allowed_cdn_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(raw_url.strip())
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if not host or host in ("cloudfront.net", "suno.ai", "suno.com"):
        return False
    return (
        host.endswith(".cloudfront.net")
        or host.endswith(".suno.ai")
        or (host.startswith("cdn") and host.endswith(".suno.com"))
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, f"Redirect blocked ({code})", headers, fp
        )


class _SunoOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_allowed_suno_page_url(resolved):
            raise urllib.error.HTTPError(
                req.full_url, code, "Redirect to non-Suno domain blocked", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    allow_suno_redirects: bool = False,
    reject_all_redirects: bool = False,
) -> tuple[bytes, str]:
    req_headers = {**DEFAULT_HEADERS, **(headers or {})}
    handlers: list[urllib.request.BaseHandler] = []
    if reject_all_redirects:
        handlers.append(_NoRedirectHandler())
    elif allow_suno_redirects:
        handlers.append(_SunoOnlyRedirectHandler())
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read(), resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code == 403 and _HAS_CURL_CFFI:
            res = _curl_requests.get(
                url,
                headers=req_headers,
                timeout=timeout,
                allow_redirects=not reject_all_redirects,
                impersonate="chrome",
            )
            if res.ok:
                if allow_suno_redirects and not is_allowed_suno_page_url(str(res.url)):
                    raise SunoError("metadata", "Tiltott átirányítás nem Suno domainre.")
                return res.content, str(res.url)
        raise


def proxy_cdn_fetch(
    url: str,
    *,
    range_header: str | None = None,
    max_bytes: int | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, str], bytes]:
    if not is_allowed_cdn_url(url):
        raise SunoError("audio", "Nem engedélyezett CDN URL.")
    req_headers = dict(DEFAULT_HEADERS)
    if range_header and re.fullmatch(r"bytes=\d+-\d*", range_header.strip()):
        req_headers["Range"] = range_header.strip()

    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        if max_bytes is not None:
            raw_len = resp_headers.get("content-length")
            if raw_len and raw_len.isdigit() and int(raw_len) > max_bytes:
                raise SunoError("chunk_required", raw_len)
            chunks: list[bytes] = []
            total = 0
            while True:
                part = resp.read(65536)
                if not part:
                    break
                total += len(part)
                if total > max_bytes:
                    raise SunoError("chunk_required", str(total))
                chunks.append(part)
            data = b"".join(chunks)
        else:
            data = resp.read()
        return status, resp_headers, data


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        **(headers or {}),
    }
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403 and _HAS_CURL_CFFI:
            res = _curl_requests.post(
                url,
                json=payload,
                headers=req_headers,
                timeout=timeout,
                impersonate="chrome",
            )
            if res.ok:
                return res.json()
            raise SunoError("rights", f"rights API hiba ({res.status_code})") from exc
        raise


class _LibCryptoBackend:
    """Zero-dependency OpenSSL libcrypto wrapper via ctypes for AES-GCM and AES-CTR."""

    EVP_CTRL_GCM_SET_IVLEN = 0x9
    EVP_CTRL_GCM_SET_TAG = 0x11

    def __init__(self) -> None:
        import sys
        from pathlib import Path

        candidates: list[str] = []
        found = ctypes.util.find_library("crypto")
        if found:
            candidates.append(found)
        if sys.platform == "win32":
            dll_dir = Path(sys.base_prefix) / "DLLs"
            for pattern in ("libcrypto-3*.dll", "libcrypto-1_1*.dll"):
                candidates.extend(str(p) for p in sorted(dll_dir.glob(pattern)))
            candidates.extend(["libcrypto-3-x64.dll", "libcrypto-3.dll"])
        else:
            candidates.extend(["libcrypto.so.3", "libcrypto.so"])

        self._lib = None
        last_err: OSError | None = None
        for cand in candidates:
            try:
                self._lib = ctypes.CDLL(cand)
                break
            except OSError as exc:
                last_err = exc
        if self._lib is None:
            raise last_err or OSError("OpenSSL libcrypto library not found")
        lib = self._lib
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
        lib.EVP_aes_128_ctr.restype = ctypes.c_void_p
        lib.EVP_aes_192_ctr.restype = ctypes.c_void_p
        lib.EVP_aes_256_ctr.restype = ctypes.c_void_p
        lib.EVP_DecryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.EVP_DecryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.EVP_DecryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_CIPHER_CTX_ctrl.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]

    def gcm_decrypt(self, key: bytes, nonce: bytes, aad: bytes, ct_and_tag: bytes) -> bytes:
        if len(ct_and_tag) < 16:
            raise ValueError("ciphertext too short")
        ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
        ctx = self._lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new failed")
        try:
            if self._lib.EVP_DecryptInit_ex(ctx, self._lib.EVP_aes_256_gcm(), None, None, None) != 1:
                raise ValueError("GCM init failed")
            if self._lib.EVP_CIPHER_CTX_ctrl(ctx, self.EVP_CTRL_GCM_SET_IVLEN, len(nonce), None) != 1:
                raise ValueError("GCM ivlen failed")
            if self._lib.EVP_DecryptInit_ex(ctx, None, None, key, nonce) != 1:
                raise ValueError("GCM key/iv init failed")
            outlen = ctypes.c_int()
            if aad and self._lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(outlen), aad, len(aad)) != 1:
                raise ValueError("GCM aad failed")
            out_buf = ctypes.create_string_buffer(len(ct) + 16)
            if ct and self._lib.EVP_DecryptUpdate(ctx, out_buf, ctypes.byref(outlen), ct, len(ct)) != 1:
                raise ValueError("GCM update failed")
            written = outlen.value if ct else 0
            tag_buf = ctypes.create_string_buffer(tag, 16)
            if self._lib.EVP_CIPHER_CTX_ctrl(ctx, self.EVP_CTRL_GCM_SET_TAG, 16, tag_buf) != 1:
                raise ValueError("GCM set tag failed")
            fin_buf = ctypes.create_string_buffer(16)
            if self._lib.EVP_DecryptFinal_ex(ctx, fin_buf, ctypes.byref(outlen)) != 1:
                raise ValueError("GCM tag verification failed")
            return out_buf.raw[:written] + fin_buf.raw[: outlen.value]
        finally:
            self._lib.EVP_CIPHER_CTX_free(ctx)

    def ctr_decrypt(self, key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
        cipher_fn = {
            16: self._lib.EVP_aes_128_ctr,
            24: self._lib.EVP_aes_192_ctr,
            32: self._lib.EVP_aes_256_ctr,
        }.get(len(key))
        if cipher_fn is None or len(iv) != 16:
            raise ValueError("Invalid AES-CTR key or IV length")
        ctx = self._lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new failed")
        try:
            if self._lib.EVP_DecryptInit_ex(ctx, cipher_fn(), None, key, iv) != 1:
                raise ValueError("CTR init failed")
            out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
            outlen = ctypes.c_int()
            if ciphertext and self._lib.EVP_DecryptUpdate(
                ctx, out_buf, ctypes.byref(outlen), ciphertext, len(ciphertext)
            ) != 1:
                raise ValueError("CTR update failed")
            written = outlen.value if ciphertext else 0
            fin_buf = ctypes.create_string_buffer(16)
            if self._lib.EVP_DecryptFinal_ex(ctx, fin_buf, ctypes.byref(outlen)) != 1:
                raise ValueError("CTR final failed")
            return out_buf.raw[:written] + fin_buf.raw[: outlen.value]
        finally:
            self._lib.EVP_CIPHER_CTX_free(ctx)


_CRYPTO_BACKEND: _LibCryptoBackend | None = None


def _get_crypto_backend() -> _LibCryptoBackend:
    global _CRYPTO_BACKEND
    if _CRYPTO_BACKEND is None:
        _CRYPTO_BACKEND = _LibCryptoBackend()
    return _CRYPTO_BACKEND


def aes_256_gcm_decrypt(key: bytes, nonce: bytes, aad: bytes, ct_and_tag: bytes) -> bytes:
    if _HAS_CRYPTOGRAPHY:
        return AESGCM(key).decrypt(nonce, ct_and_tag, aad)
    return _get_crypto_backend().gcm_decrypt(key, nonce, aad, ct_and_tag)


def aes_ctr_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    if _HAS_CRYPTOGRAPHY:
        decryptor = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
        return decryptor.update(ciphertext) + decryptor.finalize()
    return _get_crypto_backend().ctr_decrypt(key, iv, ciphertext)


def b64_to_bytes(raw: str) -> bytes:
    norm = re.sub(r"\s+", "", str(raw)).replace("-", "+").replace("_", "/")
    if not norm or len(norm) % 4 == 1 or not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", norm):
        raise SunoError("decrypt", "Érvénytelen kulcsformátum.")
    padded = norm + "=" * ((4 - len(norm) % 4) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except Exception as exc:
        raise SunoError("decrypt", "Érvénytelen base64 kulcsadat.") from exc


def detect_audio_container(data: bytes) -> str | None:
    if len(data) > 8 and data[4:8] == b"ftyp":
        return "m4a"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if len(data) >= 3 and (data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)):
        return "mp3"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 4 and data[:4] == b"OggS":
        return "ogg"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return "flac"
    return None


def media_candidates(meta: dict[str, Any]) -> list[dict[str, Any]]:
    media = meta.get("media_urls")
    valid = (
        [item for item in media if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]]
        if isinstance(media, list)
        else []
    )
    preferred = [
        item
        for item in valid
        if item.get("delivery") == "progressive" and item.get("content_type") in ("m4a-opus", "webm-opus")
    ]
    others = [item for item in valid if item not in preferred]
    candidates = preferred + others

    audio_url = meta.get("audio_url")
    if isinstance(audio_url, str) and audio_url and not any(c.get("url") == audio_url for c in candidates):
        candidates.append({"url": audio_url, "delivery": "legacy", "content_type": ""})
    return candidates


def format_duration(seconds: float | int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    total = int(round(float(seconds)))
    return f"{total // 60}:{total % 60:02d}"


def load_clip_meta(song_id: str, jwt: str | None = None) -> dict[str, Any] | None:
    headers = {"Authorization": f"Bearer {jwt}"} if jwt else {}
    for base in META_APIS:
        try:
            raw, _ = _http_get(f"{base}/api/clip/{song_id}", headers=headers, timeout=15)
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict) and (data.get("id") or data.get("title") or data.get("media_urls")):
                return data
        except Exception:
            continue
    return None


def load_aligned_lyrics(song_id: str, jwt: str | None = None) -> list[dict[str, Any]]:
    """Fetch Suno word-level alignment entries [{word, start_s, end_s}, ...]."""
    auth_headers: list[dict[str, str]] = []
    if jwt:
        auth_headers.append({"Authorization": f"Bearer {jwt}"})
    auth_headers.append({})
    for headers in auth_headers:
        for base in META_APIS:
            try:
                raw, _ = _http_get(
                    f"{base}/api/gen/{song_id}/aligned_lyrics/v2/",
                    headers=headers,
                    timeout=12,
                )
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict):
                    words = data.get("aligned_words") or data.get("alignment")
                    if isinstance(words, list) and words:
                        return words
                elif isinstance(data, list) and data:
                    return data
            except Exception:
                continue
    return []


def fetch_rights(song_id: str, jwt: str | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {jwt}"} if jwt else {}
    payload = {"content_params": {"content_id": song_id, "content_type": "clip"}}
    last_exc: Exception | None = None
    for base in META_APIS:
        try:
            rights = _http_post_json(f"{base}/api/mango/rights", payload, headers=headers, timeout=15)
            if not isinstance(rights, dict) or not isinstance(rights.get("key"), str) or not isinstance(rights.get("iv"), str):
                raise SunoError("rights", "A rights API válasza hiányos (nincs key vagy iv).")
            return rights
        except SunoError as exc:
            last_exc = exc
        except urllib.error.HTTPError as exc:
            last_exc = SunoError("rights", f"rights API hiba ({exc.code})")
        except Exception as exc:
            last_exc = SunoError("rights", f"rights API hálózati hiba: {exc}")
    if isinstance(last_exc, SunoError):
        raise last_exc
    raise SunoError("rights", "rights API hiba, próbáld újra később.")


def try_decrypt_audio(
    enc_bytes: bytes, rights: dict[str, Any], kek_input: str, song_id: str
) -> tuple[bytes, str]:
    try:
        kek = hashlib.sha256(kek_input.encode("utf-8")).digest()
        aad = song_id.encode("utf-8")

        def unwrap(b64_val: str) -> bytes:
            wrapped = b64_to_bytes(b64_val)
            if len(wrapped) < 28:
                raise ValueError("wrapped key too short")
            return aes_256_gcm_decrypt(kek, wrapped[:12], aad, wrapped[12:])

        key_raw = unwrap(rights["key"])
        iv_raw = unwrap(rights["iv"])
        if len(key_raw) not in (16, 24, 32) or len(iv_raw) != 16:
            raise ValueError("invalid AES material")
        plain = aes_ctr_decrypt(key_raw, iv_raw, enc_bytes)
        kind = detect_audio_container(plain)
        if not kind:
            raise ValueError("invalid decrypted container")
        return plain, kind
    except SunoError:
        raise
    except Exception as exc:
        raise SunoError("decrypt", "Visszafejtési hiba (nem egyező kulcs vagy sérült adat).") from exc


def decrypt_candidate(
    song_id: str,
    enc_bytes: bytes,
    jwt: str | None = None,
    on_status: Callable[[str], None] | None = None,
) -> tuple[bytes, str]:
    auth_queue: list[str | None] = [None, jwt] if jwt else [None]
    rights_error: SunoError | None = None
    decrypt_error: SunoError | None = None

    for auth in auth_queue:
        try:
            rights = fetch_rights(song_id, auth)
        except SunoError as exc:
            rights_error = exc
            continue

        kek_inputs: list[str] = []
        for candidate in (rights.get("glt"), jwt):
            if isinstance(candidate, str) and candidate and candidate not in kek_inputs:
                kek_inputs.append(candidate)

        if not kek_inputs:
            decrypt_error = SunoError("decrypt", "Hiányzik a visszafejtéshez szükséges kulcsanyag.")
            continue

        for kek_input in kek_inputs:
            if on_status:
                on_status("Hang visszafejtése...")
            try:
                return try_decrypt_audio(enc_bytes, rights, kek_input, song_id)
            except SunoError as exc:
                decrypt_error = exc

    raise decrypt_error or rights_error or SunoError("rights", "Nem sikerült lekérni a lejátszási kulcsot.")


def download_suno_audio(
    meta: dict[str, Any],
    song_id: str,
    jwt: str | None = None,
    on_status: Callable[[str], None] | None = None,
) -> tuple[bytes, str]:
    candidates = media_candidates(meta)
    if not candidates:
        raise SunoError("media", "Ehhez a Suno dalhoz nem található letölthető hangforrás.")

    last_audio_error: SunoError | None = None
    last_rights_error: SunoError | None = None
    last_decrypt_error: SunoError | None = None

    for candidate in candidates:
        media_url = candidate["url"]
        if not is_allowed_cdn_url(media_url):
            last_audio_error = SunoError("audio", "Nem engedélyezett CDN hangforrás.")
            continue

        if on_status:
            on_status("Suno hang letöltése...")
        try:
            raw_bytes, _ = _http_get(media_url, timeout=60, reject_all_redirects=True)
        except Exception:
            last_audio_error = SunoError("audio", "Hang letöltése sikertelen (hálózati vagy jogosultsági hiba).")
            continue

        if not raw_bytes:
            last_audio_error = SunoError("audio", "Üres hangadat érkezett a CDN-ről.")
            continue

        direct_kind = detect_audio_container(raw_bytes)
        if direct_kind:
            return raw_bytes, direct_kind

        if on_status:
            on_status("Lejátszási kulcs lekérése...")
        try:
            return decrypt_candidate(song_id, raw_bytes, jwt=jwt, on_status=on_status)
        except SunoError as exc:
            if exc.code == "rights":
                last_rights_error = exc
            else:
                last_decrypt_error = exc

    raise (
        last_decrypt_error
        or last_rights_error
        or last_audio_error
        or SunoError("audio", "Nem sikerült letölteni a dal hanganyagát.")
    )


def _normalize_song_entry(song_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
    duration = metadata.get("duration")
    try:
        dur_float = float(duration) if duration is not None else None
        if dur_float is not None and dur_float <= 0:
            dur_float = None
    except (TypeError, ValueError):
        dur_float = None

    title = str(meta.get("title") or song_id).strip()
    artist = str(meta.get("display_name") or meta.get("handle") or "").strip()
    tags = str(meta.get("display_tags") or metadata.get("tags") or "").strip()
    image_url = str(
        meta.get("image_large_url")
        or meta.get("image_url")
        or f"https://cdn2.suno.ai/image_large_{song_id}.jpeg"
    ).strip()
    video_url = str(meta.get("video_url") or "").strip()
    lyrics = str(metadata.get("prompt") or meta.get("prompt") or "").strip()

    return {
        "song_id": song_id,
        "title": title,
        "artist": artist,
        "duration": dur_float,
        "duration_label": format_duration(dur_float),
        "tags": tags,
        "lyrics": lyrics,
        "image_url": image_url,
        "video_url": video_url,
        "has_media": bool(media_candidates(meta)),
        "meta": meta,
    }


def _scrape_html_fallback(song_id: str, page_html: str) -> dict[str, Any]:
    title_match = re.search(
        r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']',
        page_html,
    )
    raw_title = html.unescape(title_match.group(1)) if title_match else song_id
    mp4_match = re.search(rf"https://[^\s\"'\\<>]+{re.escape(song_id)}\.mp4", page_html)
    m4a_match = re.search(rf"https://[^\s\"'\\<>]+{re.escape(song_id)}\.m4a", page_html)
    img_match = re.search(
        rf"https://[^\s\"'\\<>]+image_large_{re.escape(song_id)}\.jpeg",
        page_html,
    )
    media_urls = []
    if m4a_match:
        media_urls.append({"url": m4a_match.group(0), "delivery": "progressive", "content_type": "m4a-opus"})
    return {
        "id": song_id,
        "title": raw_title,
        "image_large_url": img_match.group(0) if img_match else f"https://cdn2.suno.ai/image_large_{song_id}.jpeg",
        "video_url": mp4_match.group(0) if mp4_match else f"https://cdn1.suno.ai/{song_id}.mp4",
        "media_urls": media_urls,
    }


def discover_suno_songs(
    url: str,
    jwt: str | None = None,
    *,
    max_songs: int = 25,
) -> list[dict[str, Any]]:
    raw_url = url.strip()
    if UUID_RE.fullmatch(raw_url):
        meta = load_clip_meta(raw_url, jwt=jwt)
        if not meta:
            raise SunoError("metadata", "Nem sikerült lekérni a Suno dal metaadatait.")
        return [_normalize_song_entry(raw_url, meta)]

    if not is_allowed_suno_page_url(raw_url):
        raise SunoError("metadata", "Csak érvényes suno.com vagy suno.ai link adható meg.")

    direct_match = SONG_PATH_RE.search(raw_url)
    page_html = ""
    final_url = raw_url

    if not direct_match:
        try:
            raw_bytes, final_url = _http_get(raw_url, timeout=25, allow_suno_redirects=True)
            page_html = raw_bytes.decode("utf-8", errors="replace")
        except Exception as exc:
            raise SunoError("metadata", f"Nem sikerült megnyitni a Suno linket: {exc}") from exc

    song_ids: list[str] = []
    for source_text in (final_url, raw_url):
        m = SONG_PATH_RE.search(source_text) or UUID_RE.search(source_text)
        if m and m.group(1) not in song_ids:
            song_ids.append(m.group(1))

    if page_html:
        for m in SONG_PATH_RE.finditer(page_html):
            sid = m.group(1)
            if sid not in song_ids:
                song_ids.append(sid)
                if len(song_ids) >= max_songs:
                    break

    if not song_ids:
        raise SunoError("metadata", "Nem található Suno dal azonosító ezen a linken.")

    entries: list[dict[str, Any]] = []
    for sid in song_ids:
        meta = load_clip_meta(sid, jwt=jwt)
        if not meta and page_html and sid == song_ids[0]:
            meta = _scrape_html_fallback(sid, page_html)
        if meta:
            entries.append(_normalize_song_entry(sid, meta))

    if not entries:
        raise SunoError("metadata", "A Suno metaadatok lekérése sikertelen volt (privát vagy törölt dal).")

    return entries


_CACHED_REFRESHED_JWT: str | None = None
_CACHED_REFRESHED_EXP: float = 0.0


def refresh_suno_jwt_from_client(client_cookie: str) -> str | None:
    """Exchange a long-lived Clerk __client cookie for a fresh Suno __session JWT."""
    global _CACHED_REFRESHED_JWT, _CACHED_REFRESHED_EXP
    import os
    import time

    cookie_val = client_cookie.strip()
    if not cookie_val:
        return None
    if cookie_val.startswith("__client="):
        cookie_val = cookie_val[len("__client=") :].strip()

    now = time.time()
    if _CACHED_REFRESHED_JWT and now < _CACHED_REFRESHED_EXP - 120:
        return _CACHED_REFRESHED_JWT

    headers = {
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Cookie": f"__client={cookie_val}",
        "Origin": "https://suno.com",
        "Referer": "https://suno.com/",
    }
    try:
        req = urllib.request.Request(
            "https://auth.suno.com/v1/client?_is_native=false",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        client_obj = data.get("response") or data
        sid = client_obj.get("last_active_session_id")
        if not sid:
            sessions = client_obj.get("sessions") or []
            if sessions and isinstance(sessions[0], dict):
                sid = sessions[0].get("id")
        if not sid:
            return None

        req2 = urllib.request.Request(
            f"https://auth.suno.com/v1/client/sessions/{sid}/tokens?_is_native=false",
            data=b"",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=15) as resp2:
            tok_data = json.loads(resp2.read().decode("utf-8", "replace"))
        jwt = tok_data.get("jwt")
        if isinstance(jwt, str) and jwt.count(".") == 2:
            _CACHED_REFRESHED_JWT = jwt
            _CACHED_REFRESHED_EXP = now + 2700  # 45 minutes cache
            return jwt
    except Exception:
        return None
    return None


def get_effective_suno_jwt(explicit_jwt: str | None = None) -> str | None:
    """Return explicit JWT, or auto-refresh via SUNO_CLIENT_COOKIE, or fall back to SUNO_JWT."""
    import os

    if explicit_jwt and explicit_jwt.strip():
        return explicit_jwt.strip()
    client_cookie = os.environ.get("SUNO_CLIENT_COOKIE", "").strip()
    if client_cookie:
        refreshed = refresh_suno_jwt_from_client(client_cookie)
        if refreshed:
            return refreshed
    env_jwt = os.environ.get("SUNO_JWT", "").strip()
    return env_jwt or None

