# Cartesia Ink STT: protocol notes

Source: docs.cartesia.ai (llms.txt -> STT pages), read 2026-12-01. Re-check before relying on details; Ink is moving fast (ink-preview "can change without notice").

## Models and languages
| Model | Languages | Keyterms | Notes |
|---|---|---|---|
| `ink-2` (stable) | en, fr, hi, ja, es (auto-detected) | 100 terms / 1,200 chars total | no language hints, no word timestamps, **no mid-stream keyterm changes** |
| `ink-preview` | 44 incl. Mandarin `zh`, Cantonese `yue` | 500 terms / 5,000 chars total | word timestamps, language hints (<=6), detected languages, mid-stream `config` |

Mandarin is **not** supported by ink-2. English (our source language) is supported by both.

## Endpoint we use: Realtime STT (Auto), `/stt/turns/websocket`
(Cartesia also has Manual `/stt/websocket` with `finalize`, and Batch `/stt` for ink-whisper only.)

```
wss://api.cartesia.ai/stt/turns/websocket
  ?model=ink-2
  &encoding=pcm_s16le
  &sample_rate=16000
  &cartesia_version=2026-08-14
  &keyterm=Term%20One&keyterm=Term2        # repeat per term; encode spaces as %20
```
- Auth: header `X-API-Key: <key>` (server-side). Browsers/clients would use a short-lived `access_token` query param instead.
- Required query params: `model`, `encoding`, `sample_rate`, `cartesia_version`.
- Optional turn tuning: `turn_start_threshold` (0.8, range 0.5-0.9), `turn_eager_end_threshold` (0.6, 0.3-0.8), `turn_end_threshold` (0.3, 0.05-0.5), `turn_end_timeout_ms` (5600, 640-11200). Must keep start > eager_end > end.
- URLs over ~8 KB get HTTP 414. 100 ink-2 keyterms fit; for ink-preview with hundreds of terms, send them in a `config` message instead.

## Client -> server
- **Audio**: binary WebSocket frames of raw PCM, no file header, mono, in the declared encoding/rate. ~100 ms chunks (3,200 bytes at 16 kHz s16le). Realtime endpoints accept audio only at speech speed (1 s audio per s).
- **Keep sending audio (silence = zeros) while muted**; if you stop sending, the server waits rather than assuming silence.
- `{"type": "close"}`: flush buffered audio, emit remaining events, then server closes the socket. Keep reading until it does.
- `{"type": "config", ...}` (ink-preview for keyterms/hints; `turn` settings on any model): `{"type":"config","keyterms":[...]}`, `{"type":"config","turn":{"end_timeout_ms":4000}}`. No reply on success; `error` event on failure, connection stays open.

## Server -> client (JSON text frames)
| type | when | fields |
|---|---|---|
| `connected` | on open (no need to wait for it before sending audio) | `request_id` |
| `turn.start` | speech begins | |
| `turn.update` | repeatedly as transcript builds | `transcript` (cumulative within turn) |
| `turn.eager_end` | model guesses turn may be over | `transcript` (ink-preview also `words`, `languages`) |
| `turn.resume` | user kept talking; ignore the preceding eager_end | |
| `turn.end` | turn definitively over | `transcript` |
| `error` | problem | `title`, `message`, `error_code`, `status_code`, `doc_url`, `request_id` |

Guarantees: each turn starts with `turn.start`; `eager_end` is followed by `end` or `resume`; `resume` only after `eager_end`; `end` closes the turn.

Behavior to build around:
- `transcript` is **cumulative per turn**, not a delta. Never concatenate updates (duplicates text).
- All emitted text is **final**: the model never revises it, so partials can be displayed immediately.
- **Discard events with empty `transcript`** (`turn.end` and `turn.eager_end` can be empty).
- Join turns with a space; turn transcripts have no separator.
- For a lecture: a "turn" can be very long. Per SPEC, translate on sentence boundaries within the cumulative transcript (diff against what was already sent), or on `eager_end`, not only `turn.end`. Consider a lower `turn_end_timeout_ms`/`end_threshold` tuning if turns run too long.

## Audio
Mic via sounddevice: capture 16 kHz mono `int16` -> `pcm_s16le`. If the declared encoding/rate is wrong the server may not error, it just transcribes garbage; verify with `ffplay -f s16le -ar 16000 -ac 1 file.raw`.

## Privacy
Audio is sent to Cartesia. Zero Data Retention is Enterprise-only (docs.cartesia.ai/enterprise/zero-data-retention). Mention in README (SPEC section 5).

## Open questions
- Cartesia's docs never mention explicit reconnect semantics or session length limits; test in Task 2/7.
- ink-preview word `words` field shape not read yet (use-the-api/stt/word-timestamps); only needed if we want timestamps.
