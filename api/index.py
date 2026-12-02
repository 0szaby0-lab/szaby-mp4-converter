"""Vercel serverless WSGI entrypoint exporting the Bottle app with path normalization."""

from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import app as bottle_app  # noqa: E402


def app(environ, start_response):
    qs = environ.get("QUERY_STRING", "")
    restored_path = None
    if qs:
        pairs = urllib.parse.parse_qsl(qs, keep_blank_values=True)
        kept_pairs = []
        for k, v in pairs:
            if k == "__path" and restored_path is None:
                restored_path = v
            else:
                kept_pairs.append((k, v))
        if restored_path is not None:
            environ["QUERY_STRING"] = urllib.parse.urlencode(kept_pairs)

    if restored_path is None:
        raw_uri = (
            environ.get("HTTP_X_ORIGINAL_PATH")
            or environ.get("HTTP_X_REWRITE_URL")
            or environ.get("RAW_URI")
            or environ.get("REQUEST_URI")
        )
        if raw_uri:
            restored_path = urllib.parse.urlsplit(raw_uri).path

    if restored_path is not None:
        norm = "/" + restored_path.lstrip("/")
        if norm.startswith("//"):
            norm = "/" + norm.lstrip("/")
        environ["PATH_INFO"] = norm

    return bottle_app(environ, start_response)


application = app
