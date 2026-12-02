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
    if qs:
        pairs = urllib.parse.parse_qsl(qs, keep_blank_values=True)
        restored_path = None
        kept_pairs = []
        for k, v in pairs:
            if k == "__path" and restored_path is None:
                restored_path = v
            else:
                kept_pairs.append((k, v))
        if restored_path is not None:
            environ["PATH_INFO"] = "/" + restored_path.lstrip("/")
            environ["QUERY_STRING"] = urllib.parse.urlencode(kept_pairs)
    return bottle_app(environ, start_response)


application = app
