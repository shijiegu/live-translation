"""Shared Cartesia Ink STT connection details. Protocol notes: docs/CARTESIA_NOTES.md."""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote, urlencode

WS_BASE = "wss://api.cartesia.ai/stt/turns/websocket"
CARTESIA_VERSION = "2026-08-14"
MAX_URL_CHARS = 7000  # docs: URLs over ~8 KB are rejected with HTTP 414


def build_url(model: str, encoding: str, sample_rate: int, keyterms: Optional[List[str]] = None,
              base: str = WS_BASE) -> str:
    params = [
        ("model", model),
        ("encoding", encoding),
        ("sample_rate", str(sample_rate)),
        ("cartesia_version", CARTESIA_VERSION),
    ] + [("keyterm", k) for k in (keyterms or [])]
    url = f"{base}?{urlencode(params, quote_via=quote)}"  # spaces -> %20, non-ASCII -> UTF-8 percent-escapes
    if len(url) > MAX_URL_CHARS:
        raise ValueError(f"connection URL is {len(url)} chars (limit ~8 KB): too many/long keyterms for ink-2")
    return url


def load_keyterms(path: Path) -> List[str]:
    """Read the `keyterms` list from keyterms.json (written by src.keyterms)."""
    return list(json.loads(path.read_text(encoding="utf-8"))["keyterms"])
