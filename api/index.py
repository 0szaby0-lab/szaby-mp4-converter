"""Vercel serverless entrypoint using BaseHTTPRequestHandler -> Bottle WSGI."""

from __future__ import annotations

import io
import json
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_IMPORT_ERROR: str | None = None
try:
    from app import app as bottle_app
except Exception:
    bottle_app = None
    _IMPORT_ERROR = traceback.format_exc()


class handler(BaseHTTPRequestHandler):
    def _handle_all(self) -> None:
        if _IMPORT_ERROR or bottle_app is None:
            payload = json.dumps({"error": "Import failed", "traceback": _IMPORT_ERROR}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        try:
            parsed = urllib.parse.urlsplit(self.path)
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            restored_path = None
            kept_pairs = []
            for k, v in pairs:
                if k == "__path" and restored_path is None:
                    restored_path = v
                else:
                    kept_pairs.append((k, v))

            if restored_path is None:
                raw_uri = (
                    self.headers.get("x-original-path")
                    or self.headers.get("x-rewrite-url")
                    or self.headers.get("x-matched-path")
                )
                if raw_uri:
                    restored_path = urllib.parse.urlsplit(raw_uri).path

            path_info = restored_path if restored_path is not None else parsed.path
            path_info = "/" + path_info.lstrip("/")
            if path_info.startswith("//"):
                path_info = "/" + path_info.lstrip("/")
            query_string = urllib.parse.urlencode(kept_pairs)

            content_len = 0
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                content_len = 0
            body = self.rfile.read(content_len) if content_len > 0 else b""

            environ = {
                "REQUEST_METHOD": self.command,
                "SCRIPT_NAME": "",
                "PATH_INFO": path_info,
                "QUERY_STRING": query_string,
                "SERVER_NAME": self.headers.get("Host", "localhost").split(":")[0],
                "SERVER_PORT": "443",
                "SERVER_PROTOCOL": "HTTP/1.1",
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "wsgi.version": (1, 0),
                "wsgi.url_scheme": "https",
                "wsgi.input": io.BytesIO(body),
                "wsgi.errors": sys.stderr,
                "wsgi.multithread": False,
                "wsgi.multiprocess": False,
                "wsgi.run_once": False,
            }
            for key, val in self.headers.items():
                norm_key = "HTTP_" + key.upper().replace("-", "_")
                if norm_key not in ("HTTP_CONTENT_TYPE", "HTTP_CONTENT_LENGTH"):
                    environ[norm_key] = val

            status_holder = ["200 OK"]
            headers_holder: list[tuple[str, str]] = []

            def start_response(status: str, headers: list[tuple[str, str]], exc_info=None) -> None:
                status_holder[0] = status
                headers_holder.clear()
                headers_holder.extend(headers)

            chunks = bottle_app(environ, start_response)
            try:
                out = b"".join(chunks)
            finally:
                if hasattr(chunks, "close"):
                    chunks.close()

            status_code = int(status_holder[0].split(" ", 1)[0])
            self.send_response(status_code)
            has_len = False
            for hk, hv in headers_holder:
                if hk.lower() == "transfer-encoding":
                    continue
                if hk.lower() == "content-length":
                    has_len = True
                self.send_header(hk, hv)
            if not has_len:
                self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        except Exception:
            payload = json.dumps({"error": "WSGI dispatch failed", "traceback": traceback.format_exc()}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def do_GET(self) -> None:
        self._handle_all()

    def do_POST(self) -> None:
        self._handle_all()

    def do_PUT(self) -> None:
        self._handle_all()

    def do_DELETE(self) -> None:
        self._handle_all()

    def do_OPTIONS(self) -> None:
        self._handle_all()

    def do_HEAD(self) -> None:
        self._handle_all()
