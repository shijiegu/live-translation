"""Record a test clip from the microphone for the keyterm A/B check (scripts/ab_keyterms.py).

Usage:
    python scripts/record_sample.py samples/talk1.wav            # record until Ctrl-C
    python scripts/record_sample.py samples/talk1.wav --seconds 60
    python scripts/record_sample.py samples/talk1.wav --mic "MacBook"

Records 16 kHz mono 16-bit WAV (exactly what the STT client sends). Speak a minute or two of your real
lecture, using deck-specific terms. Tip: also type what you said into a .txt file and pass it to
ab_keyterms.py --reference to get word-error-rates.
"""
from __future__ import annotations

import argparse
import sys
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.stt import CHUNK_FRAMES, SAMPLE_RATE, resolve_mic  # noqa: E402

import yaml  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("--seconds", type=float, help="stop automatically after this long")
    ap.add_argument("--mic", help="device index or name substring (default: mic_device in config.yaml)")
    args = ap.parse_args()

    import sounddevice as sd

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    device = resolve_mic(args.mic if args.mic is not None else cfg.get("mic_device"))
    args.out.parent.mkdir(parents=True, exist_ok=True)

    frames = 0
    t0 = time.monotonic()
    with wave.open(str(args.out), "wb") as w, sd.RawInputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK_FRAMES, device=device) as stream:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        print(f"Recording to {args.out} ... Ctrl-C to stop" + (f" (auto-stop {args.seconds:g}s)" if args.seconds else ""))
        try:
            while args.seconds is None or time.monotonic() - t0 < args.seconds:
                data, _overflow = stream.read(CHUNK_FRAMES)
                w.writeframes(bytes(data))
                frames += CHUNK_FRAMES
                print(f"\r  {frames / SAMPLE_RATE:6.1f}s", end="", flush=True)
        except KeyboardInterrupt:
            pass
    print(f"\nsaved {frames / SAMPLE_RATE:.1f}s -> {args.out}")


if __name__ == "__main__":
    main()
