"""Task 5: caption server. One command starts mic -> Cartesia STT -> Ollama translation -> browser page.

Usage:
    python -m src.server                      # mic from config.yaml, page at http://127.0.0.1:8765
    python -m src.server --mic "MacBook"      # pick a mic by index or name substring
    python -m src.server --wav talk.wav       # stream a recording at real-time pace instead of the mic
    python -m src.server --no-translate       # captions only (no Ollama needed)

Events pushed to the page over /ws (JSON):
    {"type":"partial","text":...}             live source text of the current turn (cumulative)
    {"type":"final","text":...}               turn ended
    {"type":"translation","text":...,"source":...,"latency_s":...}
    {"type":"status","component":"stt"|"mic"|"translate","state":...,"detail":...}
New browser tabs get a snapshot of the current state on connect, so a reload never shows an empty bar.
The server binds to 127.0.0.1 only (captions are never exposed to the network).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import uvicorn
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from src.cartesia import WS_BASE, load_keyterms
from src.stt import FatalSTTError, MicSource, STTClient, load_pcm, pace_file, resolve_mic
from src.translate import (OllamaTranslator, TranslationError, TranslationPipeline, load_config, load_terms,
                           make_translator)

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
Event = Dict[str, Any]
HISTORY_N = 50               # translated lines kept for new browser tabs
MAX_PARTIAL_CHARS = 600      # the page shows 2 lines; never push a whole 5-minute turn to the browser


class Hub:
    """Fan-out of events to browser clients. `publish` is synchronous and never blocks the STT stream:
    each client has a bounded queue and a slow client loses its oldest events instead of stalling others."""

    def __init__(self) -> None:
        self.clients: Set["asyncio.Queue[str]"] = set()
        self.state: Dict[str, Any] = {"partial": "", "translations": [], "status": {}}

    def publish(self, ev: Event) -> None:
        t = ev["type"]
        if t == "partial":
            self.state["partial"] = ev["text"]
        elif t == "final":
            self.state["partial"] = ""
        elif t == "translation":
            self.state["translations"] = (self.state["translations"] + [ev])[-HISTORY_N:]
        elif t == "status":
            self.state["status"][ev["component"]] = {"state": ev["state"], "detail": ev.get("detail", "")}
        msg = json.dumps(ev, ensure_ascii=False)
        for q in self.clients:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(msg)

    def snapshot(self) -> str:
        return json.dumps({"type": "snapshot", **self.state}, ensure_ascii=False)


hub = Hub()
app = FastAPI(title="live-translation captions")
_runtime: Dict[str, Any] = {}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    q: "asyncio.Queue[str]" = asyncio.Queue(maxsize=200)
    await ws.send_text(hub.snapshot())
    hub.clients.add(q)
    try:
        async def sender() -> None:
            while True:
                await ws.send_text(await q.get())

        send_t = asyncio.create_task(sender())
        try:
            while True:  # we only need to notice the disconnect; the page sends nothing
                await ws.receive_text()
        finally:
            send_t.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(q)


# ---------------------------------------------------------------------------
# Wiring: STT -> hub, STT -> translation pipeline -> hub
# ---------------------------------------------------------------------------
def stt_to_hub(ev: Event) -> None:
    t = ev.get("type")
    if t == "status":
        comp = "mic" if ev["state"].startswith(("mic", "audio")) else "stt"
        hub.publish({"type": "status", "component": comp, "state": ev["state"], "detail": ev.get("detail", "")})
    elif t in ("turn.update", "turn.eager_end"):
        text = ev.get("transcript", "")
        if text.strip():
            hub.publish({"type": "partial", "text": text[-MAX_PARTIAL_CHARS:]})
    elif t == "turn.end":
        text = ev.get("transcript", "")
        if text.strip():  # docs: empty turns must be discarded
            hub.publish({"type": "final", "text": text[-MAX_PARTIAL_CHARS:]})


def translation_to_hub(ev: Event) -> None:
    t = ev.get("type")
    if t == "translation":
        hub.publish({"type": "translation", "ts": time.strftime("%H:%M:%S"), "text": ev["text"],
                     "source": ev["source"], "latency_s": ev["latency_s"]})
        if ev.get("glossary_misses"):
            print(f"glossary miss: {', '.join(ev['glossary_misses'])}  <- {ev['source']}", flush=True)
    elif t == "translation_error":
        print(f"translation failed: {ev['error']}", file=sys.stderr, flush=True)
        hub.publish({"type": "status", "component": "translate", "state": "error", "detail": ev["error"]})


async def run_pipeline(args: argparse.Namespace, cfg: dict) -> None:
    key = os.environ.get("CARTESIA_API_KEY", "").strip()
    if not key:
        hub.publish({"type": "status", "component": "stt", "state": "fatal", "detail": "CARTESIA_API_KEY not set"})
        print("CARTESIA_API_KEY is not set (see .env.example)", file=sys.stderr)
        return

    terms = load_terms(args.no_keyterms)
    pipe: Optional[TranslationPipeline] = None
    if not args.no_translate:
        tr = make_translator(cfg, terms, args.translate_model)
        try:
            print(f"loading {tr.model} (glossary: {len(tr.glossary)} entries) ... ", end="", flush=True)
            print(f"ready in {await tr.warmup():.1f}s", flush=True)
            hub.publish({"type": "status", "component": "translate", "state": "ready", "detail": tr.model})
            pipe = TranslationPipeline(tr, translation_to_hub,
                                       max_words=cfg.get("translate", {}).get("max_words_per_chunk", 35),
                                       latency_log=ROOT / ".cache" / "latency.jsonl")
            pipe.start()
        except TranslationError as e:
            # Captions are still useful, so keep going, but say so loudly (terminal AND page).
            print(f"\nWARNING: translation is OFF: {e}", file=sys.stderr, flush=True)
            hub.publish({"type": "status", "component": "translate", "state": "fatal", "detail": str(e)})

    def on_stt(ev: Event) -> None:
        stt_to_hub(ev)
        if pipe is not None:
            pipe.handle(ev)

    keyterms: List[str] = []
    if not args.no_keyterms:
        kt = ROOT / "keyterms.json"
        if kt.is_file():
            keyterms = load_keyterms(kt)
        else:
            print("note: keyterms.json not found, running WITHOUT keyterms (run: python -m src.keyterms)",
                  file=sys.stderr)
    model = args.model or cfg["stt"]["model"]
    client = STTClient(key, model, keyterms, on_stt, base_url=WS_BASE, keep_all_audio=bool(args.wav))

    mic: Optional[MicSource] = None
    aux: List[asyncio.Task] = []
    if args.wav:
        audio_q: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
        aux.append(asyncio.create_task(pace_file(load_pcm(Path(args.wav)), audio_q)))
    else:
        mic = MicSource(resolve_mic(args.mic if args.mic is not None else cfg.get("mic_device")), on_stt)
        mic.start()
        aux.append(asyncio.create_task(mic.watchdog()))
        audio_q = mic.queue
    print(f"STT model={model}  keyterms={len(keyterms)}  translation={'on' if pipe else 'OFF'}", flush=True)

    try:
        await client.run(audio_q)
        if args.wav:  # file finished; keep the page up so the last captions stay readable
            await asyncio.Event().wait()
    except FatalSTTError as e:
        print(f"STT fatal: {e}", file=sys.stderr, flush=True)
        hub.publish({"type": "status", "component": "stt", "state": "fatal", "detail": str(e)})
        await asyncio.Event().wait()  # leave the page up, showing the red status, instead of a blank error
    finally:
        for t in aux:
            t.cancel()
        if mic:
            mic.stop()
        if pipe:
            await pipe.aclose(timeout=5)
            print(pipe.summary(), flush=True)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(run_pipeline(_runtime["args"], _runtime["cfg"]))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


app.router.lifespan_context = lifespan


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mic", help="input device index or name substring (default: mic_device in config.yaml)")
    ap.add_argument("--wav", help="stream this audio file at real-time pace instead of the microphone")
    ap.add_argument("--model", help="override stt.model")
    ap.add_argument("--translate-model", help="override translate.model")
    ap.add_argument("--no-keyterms", action="store_true")
    ap.add_argument("--no-translate", action="store_true", help="captions only")
    ap.add_argument("--host", help="default: server.host in config.yaml (127.0.0.1)")
    ap.add_argument("--port", type=int, help="default: server.port in config.yaml (8765)")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = load_config()
    srv = cfg.get("server", {})
    host, port = args.host or srv.get("host", "127.0.0.1"), args.port or int(srv.get("port", 8765))
    _runtime.update(args=args, cfg=cfg)
    print(f"caption page: http://{host}:{port}/", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
