# SPEC: Live caption + translation overlay for a PPT lecture

Status: draft v1. Owner: Shijie. Planning is done in chat Claude; code is built by Claude Code.
Anything marked **OPEN** must be resolved (and logged in docs/DECISIONS.md) before the task that depends on it.

## 1. Goal
During a lecture given from a PowerPoint deck, show live captions of the speaker (source language) and a live translation (target language) as a bar at the bottom of the screen. The audience is split between an in-person lecture hall (projector) and a Zoom cast.

## 2. Environment
- Machine: Mac (macOS), project at /Users/shijiegu/Documents/live-translation
- Presenting: PowerPoint on the same Mac; Zoom screen share of the same display
- Audio input: a single speaker mic (lapel or headset preferred; USB or Bluetooth)
- Network: venue Wi-Fi (assume variable); a wired/hotspot fallback is desirable

## 3. Languages
- Source language: English (confirm with user)
- Target language: Mandarin, Simplified (confirm with user)
- Cartesia's own pages disagree on Ink-2 language support (5 languages vs 44 vs English-only in different docs). Task 0 must verify the source language works before anything else is built.

## 4. Components
1. **Keyterm extractor**: reads the .pptx (titles, body text, speaker notes), extracts rare/technical terms and names, outputs ranked keyterms (JSON). Cartesia limit: up to 100 keyterms, 1,000 characters total.
2. **STT client**: streams mic audio to Cartesia Ink-2 over its streaming websocket, with keyterms applied. Handles partial updates and turn events (turn.start, turn.update, turn.eager_end, turn.resume, turn.end). Exact protocol: read https://docs.cartesia.ai (start at /llms.txt); do not guess the wire format.
3. **Translator**: sends finished sentences (not whole long turns) to an LLM and returns the translation. Must preserve keyterms/names, and can take a glossary. Must not block caption display.
4. **Caption server + page**: local web server pushes caption events (partial source text, final source text, translation) to a browser page over websocket/SSE. The page is a dark, high-contrast bar: source text on top, translation below, large font readable from the back of a lecture hall, with configurable font size and 2-line max rolling window.
5. **Display setup**: the page runs in a borderless, always-on-top window at the bottom of the screen the audience sees, so it appears in both the projector output and the Zoom share. Alternative (OBS overlay, Zoom caption API) is out of scope for v1.

## 5. Non-functional requirements
- Latency: partial source text visible < ~1 s after speech; translation of a sentence visible within ~2-3 s of sentence end. Measure and log it.
- Do not wait for turn.end on long lecture turns: translate on sentence boundaries or turn.eager_end.
- Resilience: if the STT or LLM connection drops, reconnect automatically and keep the page up; show a small status indicator (connected / reconnecting).
- Fallback: a documented plan to fall back to Zoom's built-in captions if the system fails live.
- Secrets: API keys only in .env (gitignored). Never print keys in logs.
- Privacy: audio goes to Cartesia and transcript text goes to the LLM provider; note this in the README so attendees can be told.

## 6. Tech choices (proposed, can be changed via DECISIONS.md)
- Python 3.11+, venv, `sounddevice` for mic capture, `python-pptx` for deck parsing
- FastAPI + websockets for the caption server; plain HTML/JS for the page (no build step)
- Translation LLM: Anthropic API (Claude Haiku class model for speed). **OPEN**: confirm provider and model string
- Config via `config.yaml` + `.env`

## 7. Out of scope (v1)
Text-to-speech / spoken translation, multiple target languages, speaker diarization, audience-side language pickers, recording/archiving transcripts (optional later).

## 8. Definition of done
A full rehearsal on the actual venue network and machine: 20+ minutes of real lecture audio with the real deck, captions + translation visible in a Zoom share, no crash, latency within targets, and keyterms demonstrably improving recognition of deck-specific terms versus no keyterms.
