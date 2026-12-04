"""Task 0 feasibility check: does Cartesia Ink stream-transcribe the configured source language?

Usage:
    python scripts/check_languages.py                  # synthesize a sample with macOS `say`
    python scripts/check_languages.py --audio my.wav   # use your own recording (any format afconvert reads)
    python scripts/check_languages.py --model ink-preview
    python scripts/check_languages.py --keyterm "Cartesia" --keyterm "Ink 2"

Reads source_lang / stt.* from config.yaml and CARTESIA_API_KEY from .env.
Wire format: docs/CARTESIA_NOTES.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import yaml
from dotenv import load_dotenv
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.cartesia import build_url  # noqa: E402  (shared with src/stt.py)

# Languages each model accepts (docs: build-with-cartesia/stt/latest, use-the-api/stt/languages).
INK2_LANGS = {"en", "fr", "hi", "ja", "es"}
INK_PREVIEW_LANGS = {
    "ar", "bn", "bg", "yue", "cs", "da", "nl", "en", "fi", "fr", "ka", "de", "el", "gu", "he", "hi",
    "hu", "id", "it", "ja", "kn", "ko", "ms", "ml", "zh", "mr", "no", "or", "pl", "pt", "pa", "ro",
    "ru", "sk", "es", "sv", "tl", "ta", "te", "th", "tr", "uk", "ur", "vi",
}

# macOS `say` voice + a sentence for each language, used only when no --audio is given.
SAMPLES = {
    "en": ("Samantha", "The quick brown fox jumps over the lazy dog. Today we will discuss gradient descent."),
    "fr": ("Thomas", "Bonjour tout le monde. Aujourd'hui nous allons parler de l'apprentissage automatique."),
    "es": ("Monica", "Hola a todos. Hoy vamos a hablar del aprendizaje automático."),
    "ja": ("Kyoko", "皆さん、こんにちは。今日は機械学習について話します。"),
    "hi": ("Lekha", "नमस्ते दोस्तों। आज हम मशीन लर्निंग के बारे में बात करेंगे।"),
    "zh": ("Tingting", "大家好。今天我们来讨论机器学习。"),
}


def base_lang(code: str) -> str:
    return code.split("-")[0].lower()


def to_pcm16k(src: Path) -> bytes:
    """Convert any audio file to 16 kHz mono 16-bit little-endian PCM using macOS afconvert."""
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "out.wav"
        subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(src), str(out)],
            check=True,
            capture_output=True,
        )
        with wave.open(str(out), "rb") as w:
            assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
            return w.readframes(w.getnframes())


def synthesize(lang: str) -> tuple[bytes, str]:
    if lang not in SAMPLES:
        sys.exit(f"No built-in sample for '{lang}'. Pass --audio path/to/recording.wav instead.")
    voice, text = SAMPLES[lang]
    with tempfile.TemporaryDirectory() as td:
        aiff = Path(td) / "sample.aiff"
        try:
            subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
            sys.exit(
                f"`say -v {voice}` failed ({e.stderr.decode().strip()}). Install that voice in System "
                "Settings > Accessibility > Spoken Content, or pass --audio."
            )
        return to_pcm16k(aiff), text


async def run(args: argparse.Namespace, audio: bytes, key: str, keyterms: list[str]) -> list[str]:
    url = build_url(args.model, "pcm_s16le", 16000, keyterms)

    turns: list[str] = []
    t0 = time.monotonic()
    first_partial = None

    async with connect(url, additional_headers={"X-API-Key": key}) as ws:

        async def sender() -> None:
            chunk = 3200  # 100 ms of 16 kHz s16le mono
            silence = b"\x00" * chunk
            for i in range(0, len(audio), chunk):
                await ws.send(audio[i : i + chunk])
                await asyncio.sleep(0.1)  # realtime pacing; the server only takes audio at speech speed
            for _ in range(20):  # 2 s trailing silence so the model closes the turn naturally
                await ws.send(silence)
                await asyncio.sleep(0.1)
            await ws.send(json.dumps({"type": "close"}))

        send_task = asyncio.create_task(sender())
        try:
            async for raw in ws:
                ev = json.loads(raw)
                t = ev.get("type")
                if t == "turn.update":
                    if first_partial is None:
                        first_partial = time.monotonic() - t0
                    print(f"  [update] {ev['transcript']}")
                elif t == "turn.eager_end":
                    print(f"  [eager_end] {ev['transcript']}")
                elif t == "turn.end":
                    print(f"  [end] {ev['transcript']!r}")
                    if ev["transcript"].strip():  # docs: discard empty turns
                        turns.append(ev["transcript"])
                elif t == "error":
                    send_task.cancel()
                    sys.exit(
                        f"Server error: {ev.get('title')} - {ev.get('message')} "
                        f"(status {ev.get('status_code')}, code {ev.get('error_code')})"
                    )
                elif t in ("connected", "turn.start", "turn.resume"):
                    pass
                else:
                    print(f"  [unhandled event] {t}")
        except ConnectionClosed as e:
            print(f"  connection closed: {e.rcvd.code if e.rcvd else '?'}")
        await send_task

    if first_partial is not None:
        print(f"  (first partial after {first_partial:.2f}s of streaming)")
    return turns


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audio", type=Path, help="audio file to transcribe instead of the synthesized sample")
    ap.add_argument("--model", help="override stt.model from config.yaml")
    ap.add_argument("--lang", help="override source_lang from config.yaml")
    ap.add_argument("--keyterm", action="append", default=[], help="repeatable")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    args.model = args.model or cfg["stt"]["model"]
    lang = base_lang(args.lang or cfg["source_lang"])

    supported = INK2_LANGS if args.model == "ink-2" else INK_PREVIEW_LANGS
    print(f"model={args.model}  source_lang={lang}")
    if lang not in supported:
        print(
            f"FINDING: '{lang}' is NOT supported by {args.model} according to the Cartesia docs. "
            f"ink-2 supports {sorted(INK2_LANGS)}; ink-preview supports 44 languages."
        )
        sys.exit(2)

    key = os.environ.get("CARTESIA_API_KEY", "").strip()
    if not key:
        sys.exit("CARTESIA_API_KEY is not set. Copy .env.example to .env and fill it in.")

    if args.audio:
        audio, expected = to_pcm16k(args.audio), None
        print(f"audio: {args.audio} ({len(audio) / 32000:.1f}s)")
    else:
        audio, expected = synthesize(lang)
        print(f"audio: synthesized with macOS `say` ({len(audio) / 32000:.1f}s)")
        print(f"expected: {expected}")

    try:
        turns = asyncio.run(run(args, audio, key, args.keyterm))
    except InvalidStatus as e:
        code = e.response.status_code
        hint = " (check CARTESIA_API_KEY)" if code in (401, 403) else ""
        sys.exit(f"WebSocket handshake rejected: HTTP {code}{hint}")

    transcript = " ".join(turns)
    print("\nTRANSCRIPT:", transcript or "(empty)")
    sys.exit(0 if transcript else 1)


if __name__ == "__main__":
    main()
