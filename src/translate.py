"""Task 4: sentence segmentation of the streaming transcript + async translation with a local Ollama model.

Usage (terminal demo; Task 5 will plug TranslationPipeline into the web server instead):
    python -m src.translate                      # mic -> captions -> translation, in the terminal
    python -m src.translate --wav talk.wav      # same, from a recording at real-time pace
    python -m src.translate --text "We recorded from the hippocampus. Prillo used SeqNMF."
    python -m src.translate --bench qwen3.5:9b qwen3.5:4b     # compare models on lecture-like sentences

Pieces:
  SentenceSegmenter    cumulative `transcript` (Cartesia) -> newly completed sentences (no waiting for turn.end)
  OllamaTranslator     one HTTP call per sentence to the local Ollama server (stdlib only, thinking disabled)
  TranslationPipeline  segmenter + ordered worker; `handle(stt_event)` NEVER blocks the STT stream; emits
                       `sentence`, `translation`, `translation_error` events; logs latency per sentence
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parent.parent
Event = Dict[str, Any]
Emit = Callable[[Event], None]

LANG_NAMES = {
    "en": "English", "zh": "Simplified Chinese (简体中文)", "zh-Hans": "Simplified Chinese (简体中文)",
    "zh-CN": "Simplified Chinese (简体中文)", "zh-Hant": "Traditional Chinese (繁體中文)",
    "ja": "Japanese", "fr": "French", "es": "Spanish", "hi": "Hindi",
}

# ---------------------------------------------------------------------------
# 1. Sentence segmentation
# ---------------------------------------------------------------------------
ABBREV = {"dr", "mr", "mrs", "ms", "prof", "fig", "figs", "eq", "eqs", "vs", "etc", "e.g", "i.e", "et al",
          "approx", "no", "cf", "al", "st", "inc", "jr", "sr", "ca", "resp", "ref", "refs", "sec", "vol"}
BOUNDARY_RE = re.compile(r"[.!?]+[\"”’)\]]*\s+")
TERMINAL_RE = re.compile(r"[.!?]+[\"”’)\]]*$")


def _is_abbrev(before: str) -> bool:
    m = re.search(r"([A-Za-z][A-Za-z.]*)$", before)
    tok = m.group(1).lower().rstrip(".") if m else ""
    return tok in ABBREV or (len(tok) == 1 and tok.isalpha() and tok not in ("i", "a"))  # "J. Smith"


class SentenceSegmenter:
    """Turns Cartesia's cumulative per-turn transcript into completed sentences, as soon as they complete.

    Cartesia text is final (never revised), so a sentence is safe to hand off once we see terminal punctuation
    followed by another word, on `eager_end` if the text ends with terminal punctuation, or on `turn.end`.
    A run-on sentence longer than `max_words` is cut at a comma/semicolon so captions don't stall for a minute.
    """

    def __init__(self, max_words: int = 35) -> None:
        self.max_words = max_words
        self.consumed = 0

    def reset(self) -> None:
        self.consumed = 0

    def feed(self, text: str, final: bool = False, eager: bool = False) -> List[str]:
        out: List[str] = []
        self.consumed = min(self.consumed, len(text))  # defensive: transcript should only ever grow
        for m in BOUNDARY_RE.finditer(text, self.consumed):
            p = m.start()
            if text[p] == "." and (_is_abbrev(text[:p]) or text[m.end():m.end() + 1].islower()):
                continue
            sentence = text[self.consumed:p + len(m.group().rstrip())].strip()
            if sentence:
                out.append(sentence)
            self.consumed = m.end()

        rest = text[self.consumed:]
        stripped = rest.strip()
        if not stripped:
            return out
        base = self.consumed + (len(rest) - len(rest.lstrip()))
        if final or (eager and TERMINAL_RE.search(stripped) and not _is_abbrev(stripped.rstrip(".!?\"”’)] "))):
            out.append(stripped)
            self.consumed = len(text)
            return out
        words = stripped.split()
        if len(words) >= self.max_words:  # run-on: cut at the last clause punctuation, else hard-cut
            cut = max(stripped.rfind(","), stripped.rfind(";"), stripped.rfind(":"))
            if cut > 0 and len(stripped[:cut].split()) >= 8:
                end = base + cut + 1
            elif len(words) >= int(self.max_words * 1.5):
                end = base + len(" ".join(words[:self.max_words]))
            else:
                return out
            out.append(text[self.consumed:end].strip())
            self.consumed = end
        return out


# ---------------------------------------------------------------------------
# 2. Ollama translator
# ---------------------------------------------------------------------------
class TranslationError(Exception):
    pass


def build_system_prompt(source: str, target: str, terms: List[str], glossary: Optional[Dict[str, str]] = None) -> str:
    glossary_terms = "; ".join(terms)
    required = "; ".join(f"{k} → {v}" for k, v in (glossary or {}).items())
    return (
        f"You are a professional simultaneous interpreter at a scientific lecture. Translate the speaker's "
        f"{source} into {target}.\n"
        "Rules:\n"
        "- Output ONLY the translation: no notes, no quotation marks, no explanations.\n"
        "- Natural, concise wording suited to live captions.\n"
        "- Keep person names, acronyms, gene/software/tool names and numbers in their original Latin form "
        "(e.g. SWR, CA1, SeqNMF). Translate other technical terms with standard scientific terminology.\n"
        "- The input is automatic speech recognition and may contain small mistakes; use the glossary and the "
        "previous sentences to infer what was meant.\n"
        + (f"MANDATORY translations (always use exactly these for these terms, also for plurals): {required}\n"
           if required else "")
        + (f"Other terms likely to occur in this lecture: {glossary_terms}\n" if glossary_terms else "")
    )


def load_glossary(path: Path) -> Dict[str, str]:
    """glossary.txt: `English term = 译文` per line; # comments; lines without a translation are ignored."""
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        term, _, zh = line.partition("=")
        if term.strip() and zh.strip():
            out[term.strip()] = zh.strip()
    return out


def glossary_hits(source: str, glossary: Dict[str, str]) -> Dict[str, str]:
    """Glossary entries whose English term occurs in `source` (case-insensitive, whole word, plurals)."""
    hits = {}
    for term, zh in glossary.items():
        parts = [re.escape(p) for p in re.split(r"[\s\-]+", term) if p]
        rx = re.compile(r"(?<!\w)" + r"[\s\-]+".join(parts) + r"(?:s|es)?(?!\w)", re.IGNORECASE)
        if rx.search(source):
            hits[term] = zh
    return hits


def glossary_misses(source: str, translation: str, glossary: Dict[str, str]) -> List[str]:
    """Glossary terms present in the source whose required translation is absent from the output."""
    return [t for t, zh in glossary_hits(source, glossary).items() if zh not in translation]


def _clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^(translation|翻译|译文)\s*[:：]\s*", "", text, flags=re.I).strip()
    if len(text) >= 2 and text[0] in "\"“「" and text[-1] in "\"”」":
        text = text[1:-1].strip()
    return text


class OllamaTranslator:
    def __init__(self, base_url: str, model: str, source_lang: str, target_lang: str, terms: List[str],
                 think: bool = False, timeout: float = 20.0, glossary: Optional[Dict[str, str]] = None) -> None:
        self.glossary = glossary or {}
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.think: Optional[bool] = think
        self.system = build_system_prompt(LANG_NAMES.get(source_lang, source_lang),
                                          LANG_NAMES.get(target_lang, target_lang), terms, self.glossary)

    # -- blocking HTTP, run in a worker thread -------------------------------------------------
    def _post(self, path: str, body: Optional[dict]) -> dict:
        req = urllib.request.Request(
            self.base_url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="GET" if body is None else "POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise TranslationError(f"Ollama HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise TranslationError(f"cannot reach Ollama at {self.base_url} ({e}). Is it running? (`ollama serve`)")

    def _chat(self, source: str, context: List[str]) -> Tuple[str, dict]:
        user = ""
        if context and len(source.split()) > 3:  # context makes the 4B model drop/transliterate repeated names in short fragments
            user += "Previous sentences (context only, do NOT translate them):\n" + "\n".join(context) + "\n\n"
        hits = glossary_hits(source, self.glossary)
        if hits:  # restate right next to the sentence: the 4B model ignores the system-prompt glossary when context is present
            user += ("Required translations for this sentence (copy these EXACTLY, e.g. a person's name stays in "
                     "Latin letters and is never written in Chinese characters): "
                     + "; ".join(f"{k} → {v}" for k, v in hits.items()) + "\n\n")
        user += f"Translate this sentence:\n{source}"
        body: Dict[str, Any] = {
            "model": self.model, "stream": False, "keep_alive": "30m",
            "messages": [{"role": "system", "content": self.system}, {"role": "user", "content": user}],
            "options": {"temperature": 0, "num_predict": 300},
        }
        if self.think is not None:
            body["think"] = self.think
        try:
            r = self._post("/api/chat", body)
        except TranslationError as e:
            if "think" in str(e).lower() and self.think is not None:  # model/server without `think` support
                self.think = None
                body.pop("think")
                r = self._post("/api/chat", body)
            else:
                raise
        text = _clean(r.get("message", {}).get("content", ""))
        if not text:
            raise TranslationError(f"empty translation from {self.model} (thinking model spending its budget?)")
        return text, {"eval_count": r.get("eval_count"), "prompt_eval_count": r.get("prompt_eval_count"),
                      "model_s": round(r.get("total_duration", 0) / 1e9, 3)}

    # -- async API ----------------------------------------------------------------------------
    async def translate(self, source: str, context: List[str]) -> Tuple[str, dict]:
        return await asyncio.get_running_loop().run_in_executor(None, self._chat, source, context)

    async def models(self) -> List[str]:
        r = await asyncio.get_running_loop().run_in_executor(None, self._post, "/api/tags", None)
        return [m["name"] for m in r.get("models", [])]

    async def warmup(self) -> float:
        """Load the model into memory (the first request can take many seconds). Returns seconds taken."""
        avail = await self.models()
        if not any(a == self.model or a.split(":")[0] == self.model for a in avail):
            raise TranslationError(f"model {self.model!r} is not pulled. Run: ollama pull {self.model}  "
                                   f"(available: {avail or 'none'})")
        t0 = time.monotonic()
        await self.translate("Hello.", [])
        return time.monotonic() - t0


# ---------------------------------------------------------------------------
# 3. Pipeline: segmenter + ordered worker (never blocks the STT stream)
# ---------------------------------------------------------------------------
@dataclass
class _Item:
    id: int
    source: str
    t_emit: float


class TranslationPipeline:
    def __init__(self, translator, emit: Emit, max_words: int = 35, context_n: int = 2,
                 latency_log: Optional[Path] = None, catchup_backlog: int = 3) -> None:
        self.translator = translator
        self.emit = emit
        self.seg = SentenceSegmenter(max_words)
        self.context_n = context_n
        self.catchup_backlog = catchup_backlog
        self.latency_log = latency_log
        self.queue: "asyncio.Queue[Optional[_Item]]" = asyncio.Queue()
        self.history: List[str] = []
        self.last_text = ""
        self.next_id = 1
        self.rows: List[dict] = []
        self._worker: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._worker = asyncio.create_task(self._run())
        if self.latency_log:
            self.latency_log.parent.mkdir(parents=True, exist_ok=True)

    async def aclose(self, timeout: float = 30) -> None:
        """Finish queued translations (bounded), then stop the worker."""
        await self.queue.put(None)
        if self._worker:
            try:
                await asyncio.wait_for(self._worker, timeout)
            except asyncio.TimeoutError:
                self._worker.cancel()

    def _flush_turn(self, text: str) -> None:
        for s in self.seg.feed(text, final=True):
            self._submit(s)
        self.seg.reset()
        self.last_text = ""

    def handle(self, ev: Event) -> None:
        """Feed STT events here. Synchronous and non-blocking: only segments text and queues sentences."""
        t = ev.get("type")
        if t == "turn.start":
            if self.last_text:  # previous turn never sent turn.end: don't lose its unfinished tail
                self._flush_turn(self.last_text)
            self.seg.reset()
        elif t in ("turn.update", "turn.eager_end"):
            text = ev.get("transcript", "")
            if text.strip():
                self.last_text = text
            # Cartesia never revises emitted text, so terminal punctuation at the END of an update is permanent:
            # hand the sentence off now instead of waiting for the next word.
            for s in self.seg.feed(text, eager=True):
                self._submit(s)
        elif t == "turn.end":
            # turn.end may carry an empty transcript (docs); then flush what the updates already showed us.
            self._flush_turn(ev.get("transcript", "") or self.last_text)

    def _submit(self, source: str) -> None:
        item = _Item(self.next_id, source, time.monotonic())
        self.next_id += 1
        self.emit({"type": "sentence", "id": item.id, "text": source})
        self.queue.put_nowait(item)

    async def _run(self) -> None:
        stop = False
        while not stop:
            first = await self.queue.get()
            if first is None:
                return
            batch = [first]
            if self.queue.qsize() >= self.catchup_backlog - 1:  # falling behind: translate the backlog as one
                while not self.queue.empty():
                    nxt = self.queue.get_nowait()
                    if nxt is None:
                        stop = True
                        break
                    batch.append(nxt)
            await self._translate_batch(batch)

    async def _translate_batch(self, batch: List[_Item]) -> None:
        source = " ".join(i.source for i in batch)
        context = self.history[-self.context_n:]
        t_start = time.monotonic()
        try:
            text, meta = await self.translator.translate(source, context)
        except Exception as e:  # keep the stream alive; the next sentence tries again
            if len(batch) > 1:  # a merged catch-up request failed: don't lose every sentence in it
                for it in batch:
                    await self._translate_batch([it])
                return
            self.emit({"type": "translation_error", "ids": [i.id for i in batch], "source": source,
                       "error": str(e)})
            return
        t_done = time.monotonic()
        self.history.append(source)
        misses = glossary_misses(source, text, getattr(self.translator, "glossary", {}))
        self.emit({"type": "translation", "ids": [i.id for i in batch], "source": source, "text": text,
                   "latency_s": round(t_done - batch[0].t_emit, 3), "glossary_misses": misses})
        for it in batch:
            row = {"ts": time.strftime("%H:%M:%S"), "id": it.id, "words": len(it.source.split()),
                   "queue_wait_s": round(t_start - it.t_emit, 3), "translate_s": round(t_done - t_start, 3),
                   "total_s": round(t_done - it.t_emit, 3), "merged": len(batch), "glossary_misses": misses, **meta}
            self.rows.append(row)
            if self.latency_log:
                with self.latency_log.open("a") as f:
                    f.write(json.dumps(row) + "\n")

    def summary(self) -> str:
        if not self.rows:
            return "no sentences translated"
        tot = sorted(r["total_s"] for r in self.rows)
        tr = sorted(r["translate_s"] for r in self.rows)

        def p(v: List[float], q: float) -> float:
            return v[min(len(v) - 1, int(q * len(v)))]
        return (f"{len(self.rows)} sentences | sentence-complete -> translation: p50 {p(tot, .5):.2f}s, "
                f"p95 {p(tot, .95):.2f}s, max {tot[-1]:.2f}s | model time: p50 {p(tr, .5):.2f}s "
                f"| SPEC target: translation within ~2-3 s of sentence end")


# ---------------------------------------------------------------------------
# 4. Terminal demo + benchmark
# ---------------------------------------------------------------------------
BENCH_SENTENCES = [
    "Today I'll talk about how the hippocampus represents choices during the change-of-mind task.",
    "We recorded from the CA1 and CA3 regions with tetrodes while the animals ran on a maze.",
    "During sharp wave ripples, or SWRs, the population replays trajectories that the animal has not taken yet.",
    "Sebastian Prillo developed SeqNMF to find repeating sequences in the spike trains without any labels.",
    "If the animal changes its mind, we see the representation switch before the behavior does.",
    "Redish and Jadhav showed that deliberation is associated with these fast sequential events.",
    "So the question is whether the hippocampus is actually computing the decision or just reflecting it.",
    "Let me show you the spectrogram of the theta oscillation at about eight hertz.",
]


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text())


def make_translator(cfg: dict, terms: List[str], model: Optional[str] = None) -> OllamaTranslator:
    t = cfg.get("translate", {})
    gpath = Path(str(t.get("glossary_path") or "glossary.txt")).expanduser()
    glossary = load_glossary(gpath if gpath.is_absolute() else ROOT / gpath)
    return OllamaTranslator(t.get("base_url", "http://localhost:11434"), model or t.get("model", "qwen3.5:4b"),
                            cfg["source_lang"], cfg["target_lang"], terms, think=bool(t.get("think", False)),
                            glossary=glossary)


def load_terms(no_keyterms: bool) -> List[str]:
    from src.cartesia import load_keyterms
    kt = ROOT / "keyterms.json"
    return [] if no_keyterms or not kt.is_file() else load_keyterms(kt)


class TranslationPrinter:
    def __call__(self, ev: Event) -> None:
        t = ev.get("type")
        if t == "translation":
            print(f"\r\033[K{time.strftime('%H:%M:%S')}  EN  {ev['source']}\n          ZH  \033[1m{ev['text']}\033[0m"
                  f"  \033[2m({ev['latency_s']:.1f}s)\033[0m"
                  + (f"  \033[33m⚠ glossary miss: {', '.join(ev['glossary_misses'])}\033[0m" if ev.get("glossary_misses") else ""),
                  flush=True)
        elif t == "translation_error":
            print(f"\r\033[K\033[31m! translation failed: {ev['error']}\033[0m\n          (EN) {ev['source']}", flush=True)


async def run_bench(models: List[str], cfg: dict, terms: List[str]) -> int:
    for model in models:
        tr = make_translator(cfg, terms, model)
        print(f"\n=== {model} ===")
        try:
            print(f"load/warm-up: {await tr.warmup():.1f}s")
        except TranslationError as e:
            print(f"  skipped: {e}")
            continue
        times, ctx = [], []
        for s in BENCH_SENTENCES:
            t0 = time.monotonic()
            try:
                text, meta = await tr.translate(s, ctx[-2:])
            except TranslationError as e:
                print(f"  failed: {e}")
                break
            dt = time.monotonic() - t0
            times.append(dt)
            ctx.append(s)
            print(f"  {dt:4.1f}s  {meta.get('eval_count') or '?':>3} tok  {s}\n                 -> {text}")
        if times:
            times.sort()
            print(f"  p50 {statistics.median(times):.2f}s  max {times[-1]:.2f}s  (target: <= 2-3 s per sentence, "
                  f"measured on an idle machine - re-test with Zoom + PowerPoint running)")
    return 0


async def amain(args: argparse.Namespace) -> int:
    cfg = load_config()
    terms = load_terms(args.no_keyterms)
    if args.bench:
        return await run_bench(args.bench, cfg, terms)

    tr = make_translator(cfg, terms, args.translate_model)
    try:
        print(f"loading {tr.model} (glossary: {len(tr.glossary)} entries) ... ", end="", flush=True)
        print(f"ready in {await tr.warmup():.1f}s")
    except TranslationError as e:
        print(f"\n{e}", file=sys.stderr)
        return 1

    printer = TranslationPrinter()
    pipe = TranslationPipeline(tr, printer, max_words=cfg.get("translate", {}).get("max_words_per_chunk", 35),
                               latency_log=ROOT / ".cache" / "latency.jsonl")
    pipe.start()
    log_path = ROOT / ".cache" / f"stt_events-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ev_log = log_path.open("w")

    def on_stt(ev: Event) -> None:  # raw event log: evidence for diagnosing odd Cartesia behavior later
        ev_log.write(json.dumps({"t": round(time.monotonic(), 3), **ev}, ensure_ascii=False) + "\n")
        pipe.handle(ev)

    try:
        if args.text:
            pipe.handle({"type": "turn.end", "transcript": args.text})
        else:
            from src import stt
            await stt.amain(args, on_event_extra=on_stt, quiet_finals=True)
    finally:
        await pipe.aclose()
        ev_log.close()
        print("\n" + pipe.summary())
        print("per-sentence log: .cache/latency.jsonl   raw STT events: .cache/stt_events-*.jsonl")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--text", help="translate this text directly (no STT)")
    ap.add_argument("--bench", nargs="+", metavar="MODEL", help="benchmark these Ollama models and exit")
    ap.add_argument("--translate-model", help="override translate.model from config.yaml")
    ap.add_argument("--wav")
    ap.add_argument("--mic")
    ap.add_argument("--model", help="STT model override")
    ap.add_argument("--keyterms")
    ap.add_argument("--no-keyterms", action="store_true")
    ap.add_argument("--url", help=argparse.SUPPRESS)
    args = ap.parse_args()
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
