"""Task 3: run the SAME recording through Ink-2 with and without keyterms and compare.

Usage:
    python scripts/ab_keyterms.py samples/talk1.wav
    python scripts/ab_keyterms.py samples/talk1.wav --reference samples/talk1.txt   # adds word error rates
    python scripts/ab_keyterms.py samples/talk1.wav --sequential                    # one connection at a time

Any audio file macOS afconvert can read works; record one with scripts/record_sample.py. Audio is streamed
in real time (Cartesia only accepts speech-speed audio), so a 2-minute clip takes ~2 minutes; the two runs go
in parallel by default (use --sequential if your Cartesia plan limits concurrent connections).

Reports: (1) which of YOUR keyterms were transcribed how many times with vs without, (2) a word-level diff
of the two transcripts, (3) optional WER against a reference you typed. Results saved under .cache/ab/.
"""
from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.cartesia import load_keyterms  # noqa: E402
from src.stt import FatalSTTError, STTClient, load_pcm, pace_file  # noqa: E402


async def transcribe(pcm: bytes, key: str, model: str, keyterms: List[str], label: str) -> str:
    finals: List[str] = []

    def on_event(ev: dict) -> None:
        t = ev.get("type")
        if t == "turn.end" and ev.get("transcript", "").strip():
            finals.append(ev["transcript"].strip())
        elif t == "status" and ev["state"] == "reconnecting":
            print(f"  [{label}] reconnecting: {ev['detail']}", file=sys.stderr)

    q: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
    feeder = asyncio.create_task(pace_file(pcm, q))
    try:
        await STTClient(key, model, keyterms, on_event, keep_all_audio=True).run(q)
    finally:
        feeder.cancel()
    return " ".join(finals)  # docs: join turns with a space


# ---------------------------------------------------------------------------
def words(text: str) -> List[str]:
    """Lowercase tokens for comparison; hyphens count as spaces so 'change-of-mind' == 'change of mind'."""
    return re.findall(r"[\w']+", text.lower().replace("’", "'").replace("-", " "))


def term_regex(term: str) -> "re.Pattern[str]":
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", term.strip()) if p]
    return re.compile(r"(?<![\w])" + r"[\s\-]+".join(parts) + r"(?![\w])", re.IGNORECASE)


def wer(ref: List[str], hyp: List[str]) -> float:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return prev[-1] / max(len(ref), 1)


def diff_lines(a: str, b: str, context: int = 3) -> List[str]:
    wa, wb = a.split(), b.split()
    na, nb = words(a), words(b)
    out: List[str] = []
    if len(na) != len(wa) or len(nb) != len(wb):  # punctuation/hyphen tokenization differs: diff on normalized words
        wa, wb = na, nb
    else:
        na, nb = [re.sub(r"[^\w']", "", w.lower()) for w in wa], [re.sub(r"[^\w']", "", w.lower()) for w in wb]
    sm = difflib.SequenceMatcher(a=na, b=nb, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        pre = " ".join(wa[max(0, i1 - context):i1])
        post = " ".join(wa[i2:i2 + context])
        out.append(f"  …{pre} [{' '.join(wa[i1:i2]) or '∅'}  →  {' '.join(wb[j1:j2]) or '∅'}] {post}…")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audio", type=Path)
    ap.add_argument("--reference", type=Path, help="text file with what was actually said (for WER)")
    ap.add_argument("--keyterms", type=Path, default=ROOT / "keyterms.json")
    ap.add_argument("--model", help="override stt.model")
    ap.add_argument("--sequential", action="store_true")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    key = os.environ.get("CARTESIA_API_KEY", "").strip()
    if not key:
        sys.exit("CARTESIA_API_KEY is not set (see .env.example)")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    model = args.model or cfg["stt"]["model"]
    keyterms = load_keyterms(args.keyterms)
    pcm = load_pcm(args.audio)
    secs = (len(pcm) - 2 * 1600 * 25) / 32000
    print(f"{args.audio.name}: {secs:.0f}s of audio, model={model}, {len(keyterms)} keyterms. "
          f"Streaming in real time ({'sequential, ~' + str(int(secs * 2)) if args.sequential else '~' + str(int(secs))}s)...")

    async def both() -> List[str]:
        if args.sequential:
            a = await transcribe(pcm, key, model, [], "without")
            b = await transcribe(pcm, key, model, keyterms, "with")
            return [a, b]
        return list(await asyncio.gather(transcribe(pcm, key, model, [], "without"),
                                         transcribe(pcm, key, model, keyterms, "with")))

    try:
        without, with_kt = asyncio.run(both())
    except FatalSTTError as e:
        sys.exit(f"Cartesia refused the request: {e}")

    # --- 1. keyterm tally -------------------------------------------------
    rows = []
    for t in keyterms:
        rx = term_regex(t)
        a, b = len(rx.findall(without)), len(rx.findall(with_kt))
        if a or b:
            rows.append((t, a, b))
    print("\n== Your keyterms found in each transcript (count without -> with) ==")
    for t, a, b in sorted(rows, key=lambda r: -(abs(r[2] - r[1]) * 100 + r[2])):
        mark = "  <- gained" if b > a else ("  <- LOST" if b < a else "")
        print(f"  {t:<28} {a:>3} -> {b:<3}{mark}")
    if not rows:
        print("  (none of the keyterms appeared in either transcript)")

    # --- 2. diff ----------------------------------------------------------
    d = diff_lines(without, with_kt)
    print(f"\n== Differences: [without  →  with]  ({len(d)} places) ==")
    print("\n".join(d) if d else "  transcripts are identical")

    # --- 3. WER -----------------------------------------------------------
    result: Dict[str, object] = {"audio": args.audio.name, "model": model, "seconds": round(secs, 1),
                                 "keyterms": len(keyterms), "without": without, "with": with_kt}
    if args.reference:
        ref = words(args.reference.read_text(encoding="utf-8"))
        w0, w1 = wer(ref, words(without)), wer(ref, words(with_kt))
        print(f"\n== Word error rate vs {args.reference.name} ({len(ref)} words) ==")
        print(f"  without keyterms: {w0:6.1%}\n  with keyterms:    {w1:6.1%}   ({'better' if w1 < w0 else 'worse' if w1 > w0 else 'same'})")
        result.update({"wer_without": round(w0, 4), "wer_with": round(w1, 4)})

    out_dir = ROOT / ".cache" / "ab"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{args.audio.stem}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"\nsaved {out.relative_to(ROOT)}")
    print("Caveat: one recording is a small sample; if the differences are few, record more before concluding.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
