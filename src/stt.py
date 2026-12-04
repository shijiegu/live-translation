"""Task 2: live microphone -> Cartesia Ink-2 -> terminal transcript.

Usage:
    python -m src.stt --list-devices          # show input devices, then exit
    python -m src.stt                         # mic from config.yaml (mic_device), keyterms from keyterms.json
    python -m src.stt --mic "MacBook"         # pick a mic by index or name substring
    python -m src.stt --no-keyterms           # same, without keyterms (for A/B comparison, Task 3)
    python -m src.stt --wav talk.wav          # stream a file at real-time pace instead of the mic

Design: `STTClient` owns the websocket (connect, stream, reconnect with backoff) and reports everything
through an `on_event(dict)` callback, so Task 4/5 can reuse it unchanged. `terminal_printer` is just one
consumer. Event dicts are Cartesia's own (`turn.start`, `turn.update`, ...) plus our `status` events.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import yaml
from dotenv import load_dotenv
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from src.cartesia import WS_BASE, build_url, load_keyterms

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_RATE = 16000
ENCODING = "pcm_s16le"
CHUNK_MS = 100
CHUNK_FRAMES = SAMPLE_RATE * CHUNK_MS // 1000          # 1600 frames
CHUNK_BYTES = CHUNK_FRAMES * 2                          # int16 mono
MAX_BUFFER_CHUNKS = 30                                  # while disconnected keep only the last ~3 s of audio
BACKOFF = [0.5, 1, 2, 4, 8, 10]
STABLE_AFTER_S = 10                                     # a session this long resets the backoff

Event = Dict[str, Any]
EventHandler = Callable[[Event], None]


class FatalSTTError(Exception):
    """Do not retry: bad key, bad parameters, etc."""


# ---------------------------------------------------------------------------
# Audio sources (producers of 100 ms PCM chunks; `None` = end of stream)
# ---------------------------------------------------------------------------
def list_devices() -> None:
    import sounddevice as sd

    default_in = sd.default.device[0]
    print("Input devices (use the index or a name substring as mic_device in config.yaml):")
    for i, dev in enumerate(sd.query_devices()):
        if dev["max_input_channels"] > 0:
            mark = "  (default)" if i == default_in else ""
            print(f"  [{i}] {dev['name']}  - {dev['max_input_channels']} ch, "
                  f"{dev['default_samplerate']:.0f} Hz{mark}")


def resolve_mic(spec: Union[None, int, str]) -> Optional[int]:
    """None -> system default (returns None). int / digit string -> index. Otherwise name substring."""
    import sounddevice as sd

    if spec is None or spec == "":
        return None
    if isinstance(spec, int) or str(spec).strip().isdigit():
        idx = int(spec)
        info = sd.query_devices()
        if idx >= len(info) or info[idx]["max_input_channels"] < 1:
            raise SystemExit(f"mic_device {idx} is not an input device. Run: python -m src.stt --list-devices")
        return idx
    matches = [i for i, d in enumerate(sd.query_devices())
               if d["max_input_channels"] > 0 and str(spec).lower() in d["name"].lower()]
    if not matches:
        raise SystemExit(f"no input device matching {spec!r}. Run: python -m src.stt --list-devices")
    if len(matches) > 1:
        names = [sd.query_devices(i)["name"] for i in matches]
        raise SystemExit(f"{spec!r} is ambiguous ({names}); use the index instead")
    return matches[0]


class MicSource:
    """sounddevice capture -> asyncio queue. The callback thread never blocks; if the consumer lags,
    the oldest chunk is dropped (stale audio is worse than a gap for live captions)."""

    def __init__(self, device: Optional[int], on_event: EventHandler) -> None:
        self.device = device
        self.on_event = on_event
        self.queue: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue(maxsize=MAX_BUFFER_CHUNKS)
        self._stream = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.last_chunk_at = time.monotonic()
        self.silent_chunks = 0
        self.dropped = 0

    def _put(self, data: bytes) -> None:  # runs on the event loop thread
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(data)

    def _callback(self, indata, frames, time_info, status) -> None:  # runs on the PortAudio thread
        if status:
            self.on_event({"type": "status", "state": "audio_warning", "detail": str(status)})
        data = bytes(indata)
        self.last_chunk_at = time.monotonic()
        self.silent_chunks = self.silent_chunks + 1 if not any(data) else 0
        assert self._loop is not None
        self._loop.call_soon_threadsafe(self._put, data)

    def start(self) -> None:
        import sounddevice as sd

        self._loop = asyncio.get_running_loop()
        try:
            self._stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK_FRAMES,
                device=self.device, callback=self._callback)
            self._stream.start()
        except Exception as e:  # PortAudioError, permission problems, bad rate...
            raise SystemExit(f"could not open the microphone: {e}\n"
                             "Check System Settings > Privacy & Security > Microphone for your terminal / VS Code.")
        name = sd.query_devices(self.device if self.device is not None else sd.default.device[0])["name"]
        self.on_event({"type": "status", "state": "mic_open", "detail": name})

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(None)  # end-of-stream marker: the client sends "close" and drains

    async def watchdog(self) -> None:
        """Warn about the two classic silent failures: denied mic permission (all-zero audio) and a dead device."""
        warned_zero = warned_dead = False
        while True:
            await asyncio.sleep(1)
            if time.monotonic() - self.last_chunk_at > 2 and not warned_dead:
                self.on_event({"type": "status", "state": "mic_lost",
                               "detail": "no audio from the microphone for 2 s (unplugged / asleep?)"})
                warned_dead = True
            elif time.monotonic() - self.last_chunk_at <= 2:
                warned_dead = False
            if self.silent_chunks >= 50 and not warned_zero:  # 5 s of exact digital zeros
                self.on_event({"type": "status", "state": "mic_silent",
                               "detail": "microphone delivers pure silence - is mic permission denied for this "
                                         "app, or is the device muted?"})
                warned_zero = True
            elif self.silent_chunks == 0:
                warned_zero = False


def load_pcm(path: Path) -> bytes:
    """Convert any audio file to 16 kHz mono s16le PCM (macOS afconvert), plus 2.5 s of trailing silence."""
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "o.wav"
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(path), str(out)],
                       check=True, capture_output=True)
        with wave.open(str(out), "rb") as w:
            pcm = w.readframes(w.getnframes())
    return pcm + b"\x00" * (CHUNK_BYTES * 25)  # silence lets the last turn close naturally


async def pace_file(pcm: bytes, q: "asyncio.Queue[Optional[bytes]]") -> None:
    """Feed a file at real-time speed (the realtime endpoint only accepts audio at speech speed)."""
    for i in range(0, len(pcm), CHUNK_BYTES):
        await q.put(pcm[i:i + CHUNK_BYTES])
        await asyncio.sleep(CHUNK_MS / 1000)
    await q.put(None)


# ---------------------------------------------------------------------------
# Websocket client with reconnect
# ---------------------------------------------------------------------------
class STTClient:
    def __init__(self, api_key: str, model: str, keyterms: List[str], on_event: EventHandler,
                 base_url: str = WS_BASE, keep_all_audio: bool = False) -> None:
        """keep_all_audio: never discard queued audio (use for files, where completeness beats freshness).
        For a live mic the default keeps captions fresh: after a RE-connect only the newest ~1 s is replayed."""
        self.keep_all_audio = keep_all_audio
        self._connected_before = False
        self.api_key = api_key
        self.on_event = on_event
        self.url = build_url(model, ENCODING, SAMPLE_RATE, keyterms, base=base_url)

    def _status(self, state: str, detail: str = "") -> None:
        self.on_event({"type": "status", "state": state, "detail": detail})

    async def run(self, audio: "asyncio.Queue[Optional[bytes]]") -> None:
        """Stream until the audio queue yields None (then drain and return) or the task is cancelled."""
        attempt = 0
        eof = False
        while not eof:
            started = time.monotonic()
            try:
                self._status("connecting")
                eof = await self._session(audio)
                if eof:
                    break
                raise ConnectionError("server closed the connection")
            except asyncio.CancelledError:
                raise
            except InvalidStatus as e:
                code = e.response.status_code
                if code in (400, 401, 403, 404, 414):  # retrying cannot fix these
                    hint = {401: "check CARTESIA_API_KEY", 403: "key lacks access", 414: "too many keyterms"}.get(code, "")
                    raise FatalSTTError(f"handshake rejected: HTTP {code} {hint}".strip())
                err = f"HTTP {code}"
            except FatalSTTError:
                raise
            except (ConnectionClosed, InvalidHandshake, OSError, asyncio.TimeoutError, ConnectionError) as e:
                err = f"{type(e).__name__}: {e}"
            if time.monotonic() - started > STABLE_AFTER_S:
                attempt = 0
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            attempt += 1
            self._status("reconnecting", f"{err}; retry in {delay:g}s")
            await asyncio.sleep(delay)

    async def _session(self, audio: "asyncio.Queue[Optional[bytes]]") -> bool:
        """One websocket session. Returns True if the audio source ended (clean close)."""
        async with connect(self.url, additional_headers={"X-API-Key": self.api_key},
                           open_timeout=10, max_size=None) as ws:
            self._status("connected")
            # After a RE-connect, audio queued while we were down is stale: keep only the newest ~1 s so captions
            # catch up. NOT on the first connection: speech captured while the socket was opening must not be lost.
            if self._connected_before and not self.keep_all_audio:
                dropped = 0
                while audio.qsize() > 10:
                    audio.get_nowait()
                    dropped += 1
                if dropped:
                    self._status("audio_skipped", f"{dropped * CHUNK_MS / 1000:.1f}s of stale audio dropped after reconnect")
            self._connected_before = True
            eof = asyncio.Event()

            async def sender() -> None:
                while True:
                    chunk = await audio.get()
                    if chunk is None:
                        await ws.send(json.dumps({"type": "close"}))  # server flushes buffered audio, then closes
                        eof.set()
                        return
                    await ws.send(chunk)

            async def receiver() -> None:
                async for raw in ws:
                    ev = json.loads(raw)
                    if ev.get("type") == "error":
                        status = ev.get("status_code", 0)
                        msg = f"{ev.get('title')}: {ev.get('message')}"
                        if 400 <= int(status or 0) < 500:
                            raise FatalSTTError(msg)
                        raise ConnectionError(msg)
                    self.on_event(ev)

            send_t = asyncio.create_task(sender())
            recv_t = asyncio.create_task(receiver())
            try:
                done, _ = await asyncio.wait({send_t, recv_t}, return_when=asyncio.FIRST_COMPLETED)
                if recv_t in done:  # receiver ended first: connection dropped (or server closed after our close)
                    recv_t.result()
                    return eof.is_set()
                send_t.result()           # sender finished: source ended; wait for the server to drain + close
                await asyncio.wait_for(recv_t, timeout=15)
                return True
            finally:
                for t in (send_t, recv_t):
                    t.cancel()
                await asyncio.gather(send_t, recv_t, return_exceptions=True)


# ---------------------------------------------------------------------------
# Terminal consumer
# ---------------------------------------------------------------------------
class TerminalPrinter:
    """Live partial on one line (rewritten in place, tail only), finals as permanent lines."""

    def __init__(self, show_finals: bool = True) -> None:
        self.show_finals = show_finals
        self.partial_shown = False
        self.turn_started: Optional[float] = None
        self.updates = 0
        self.turns = 0

    def _clear(self) -> None:
        if self.partial_shown:
            sys.stdout.write("\r\033[K")
            self.partial_shown = False

    def __call__(self, ev: Event) -> None:
        t = ev.get("type")
        if t == "status":
            self._clear()
            state = ev["state"]
            icon = {"connected": "●", "connecting": "…", "reconnecting": "↻", "mic_open": "🎙"}.get(state, "!")
            print(f"\033[2m{icon} {state}{': ' + ev['detail'] if ev.get('detail') else ''}\033[0m", flush=True)
        elif t == "turn.start":
            self.turn_started, self.updates = time.monotonic(), 0
        elif t in ("turn.update", "turn.eager_end"):
            text = ev.get("transcript", "")
            if not text.strip():
                return
            self.updates += t == "turn.update"
            cols = shutil.get_terminal_size((100, 20)).columns
            tail = text if len(text) <= cols - 4 else "…" + text[-(cols - 5):]
            sys.stdout.write("\r\033[K\033[2m" + tail + "\033[0m")
            sys.stdout.flush()
            self.partial_shown = True
        elif t == "turn.end":
            self._clear()
            text = ev.get("transcript", "")
            if text.strip():  # docs: empty turns must be discarded
                self.turns += 1
            if text.strip() and self.show_finals:
                dur = f"{time.monotonic() - self.turn_started:.1f}s" if self.turn_started else "?"
                print(f"{time.strftime('%H:%M:%S')}  {text}  \033[2m({dur}, {self.updates} updates)\033[0m", flush=True)
            self.turn_started = None
        # turn.resume / connected: nothing to show


# ---------------------------------------------------------------------------
async def amain(args: argparse.Namespace, on_event_extra: Optional[EventHandler] = None,
                quiet_finals: bool = False) -> int:
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    key = os.environ.get("CARTESIA_API_KEY", "").strip()
    if not key:
        print("CARTESIA_API_KEY is not set (see .env.example)", file=sys.stderr)
        return 1

    keyterms: List[str] = []
    if not args.no_keyterms:
        kt = Path(args.keyterms) if args.keyterms else ROOT / "keyterms.json"
        if kt.is_file():
            keyterms = load_keyterms(kt)
        else:
            print(f"note: {kt.name} not found, running WITHOUT keyterms (run: python -m src.keyterms)",
                  file=sys.stderr)
    model = args.model or cfg["stt"]["model"]
    printer = TerminalPrinter(show_finals=not quiet_finals)

    def handler(ev: Event) -> None:  # terminal display first, then any extra consumer (e.g. translation)
        printer(ev)
        if on_event_extra is not None:
            on_event_extra(ev)

    print(f"model={model}  keyterms={len(keyterms)}  (Ctrl-C to stop)")

    client = STTClient(key, model, keyterms, handler, base_url=args.url or WS_BASE, keep_all_audio=bool(args.wav))
    tasks: List[asyncio.Task] = []
    mic: Optional[MicSource] = None
    if args.wav:
        audio_q: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
        tasks.append(asyncio.create_task(pace_file(load_pcm(Path(args.wav)), audio_q)))
    else:
        mic = MicSource(resolve_mic(args.mic if args.mic is not None else cfg.get("mic_device")), handler)
        mic.start()
        tasks.append(asyncio.create_task(mic.watchdog()))
        audio_q = mic.queue

    run_task = asyncio.create_task(client.run(audio_q))
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
    stop_task = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if run_task not in done:  # Ctrl-C: end the stream so the server flushes its last words, then exit
            if mic:
                mic.stop()
            else:
                await audio_q.put(None)
            try:
                await asyncio.wait_for(run_task, timeout=8)
            except asyncio.TimeoutError:
                run_task.cancel()
            except FatalSTTError:
                pass
        run_task.result() if run_task.done() and not run_task.cancelled() else None
        return 0
    except FatalSTTError as e:
        printer({"type": "status", "state": "fatal", "detail": str(e)})
        return 1
    finally:
        for t in tasks + [stop_task]:
            t.cancel()
        if mic:
            mic.stop()
        print(f"\n{printer.turns} turns transcribed")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--mic", help="input device index or name substring (default: mic_device in config.yaml)")
    ap.add_argument("--wav", help="stream this audio file at real-time pace instead of the microphone")
    ap.add_argument("--model", help="override stt.model")
    ap.add_argument("--keyterms", help="path to keyterms.json (default: ./keyterms.json)")
    ap.add_argument("--no-keyterms", action="store_true")
    ap.add_argument("--url", help=argparse.SUPPRESS)  # websocket base URL override, for tests
    args = ap.parse_args()
    if args.list_devices:
        list_devices()
        return
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
