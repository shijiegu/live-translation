# TASKS

Rules: do one task at a time, in order. Mark `[x]` only after you have run it and it works. After each task, report: what changed, how to run it, what is untested. Stop and ask before changing architecture or adding dependencies not listed in SPEC.md.

## Task 0: Setup and Cartesia feasibility check
- [x] Create venv, `requirements.txt`, `.gitignore` (include .env), `.env.example` (CARTESIA_API_KEY, ANTHROPIC_API_KEY), `config.yaml` (source_lang, target_lang, pptx_path, mic_device)
- [x] Read Cartesia docs (https://docs.cartesia.ai, /llms.txt) for the Ink-2 streaming STT websocket and keyterm parameters; summarize the protocol in docs/CARTESIA_NOTES.md
- [x] Write `scripts/check_languages.py` that tests Ink-2 with a short audio sample in the configured source language and prints the transcript
  - Verified 2026-12-01: ink-2 returned a correct English transcript (macOS `say` sample, first partial ~1.25 s into streaming).
- Done when: transcript returned for the source language, or a clear finding that it is unsupported (report to me before continuing)

## Task 1: Keyterm extractor
- [x] `src/keyterms.py`: read the .pptx (titles, body, notes); extract and rank rare/technical terms, names, acronyms; drop common words
- [x] Output `keyterms.json`, enforcing the ink-2 limit: 100 terms / 1,000 characters (docs allow 1,200; we keep margin, see DECISIONS.md)
- [x] CLI: `python -m src.keyterms path/to/deck.pptx`
- Done when: run on my real deck, output looks sensible; I review the list
  - Verified 2026-12-01 on Exit_Seminar.pptx (137 slides): 100 terms / 781 chars; user reviewed via keywords.txt. All 100 terms accepted by ink-2 on a live connection.

## Task 2: Mic to live transcript (terminal)
- [x] `src/stt.py`: capture mic with sounddevice (list devices, choose via config), stream to Ink-2 with keyterms loaded
- [x] Print partial and final transcripts to the terminal; handle turn events
- [x] Reconnect on dropped connection
- Done when: I speak for 2 minutes using deck terms and the transcript is correct and live
  - User confirmed 2026-12-01: `python -m src.stt --mic "MacBook"` works with the MacBook mic (live mic -> Cartesia). Verified by me: mic capture (local), file->Cartesia with keyterms (live), reconnect/backoff/401/clean-close (local fake server). Still NOT verified: USB/Bluetooth mic, sessions much longer than a few minutes, reconnect against the real service.

## Task 3: Keyterm A/B check
- [x] Script that runs the same recorded audio with and without keyterms and diffs the results
- Done when: I can see whether keyterms help on my terms
  - Tooling verified 2026-12-01 on a synthetic clip (scripts/ab_keyterms.py, scripts/record_sample.py). PENDING USER: run it on a real recording of your voice with deck terms; the synthetic result (WER 30% -> 15%) is not evidence for your real talk.

## Task 4: Translation
- [x] `src/translate.py`: sentence segmentation of streaming text; async translation via a local Ollama model (not Anthropic) with glossary of keyterms; never block the transcript stream
- [x] Prereq: Ollama 0.40.19 installed, qwen3.5:4b pulled (user, 2026-12-01); HTTP via stdlib urllib, no new dependency
- [x] Log latency per sentence (.cache/latency.jsonl + p50/p95 summary)
- Done when: terminal shows source and translation, latency within SPEC targets (report the numbers)
  - Verified 2026-12-01 with REAL Ollama qwen3.5:4b + live Cartesia (recorded audio, 3 parallel runs): sentence-complete -> translation p50 0.34 s, max 0.68 s (model alone: bench p50 0.33 s, max 0.62 s over 8 lecture sentences), well inside the 2-3 s target. Chinese output is readable; the glossary corrected misheard names ("Jotof" -> "Jadhav").
  - Glossary (2026-12-01): `glossary.txt` (`English term = 中文译文`, path via translate.glossary_path) is injected into the prompt as MANDATORY translations, and every output is checked (a "glossary miss" is printed/logged if the model ignored an entry). Verified on the real 4B model: tetrode -> 四电极 and SWR -> 尖波涟漪 followed in all 4 test sentences; without the glossary: 四极电极 / 快速重复 (wrong). Latency unchanged (0.2-0.5 s).
  - NOT verified: a live human voice through mic -> translation (user test: `python -m src.translate --mic "MacBook"`), latency while Zoom + PowerPoint are running, qwen3.5:9b / other models (only 4b pulled).
  - Google Translate question: not needed on these numbers; revisit only if the user wants it (privacy/glossary trade-offs in chat).

## Task 5: Caption server and page
- [x] `src/server.py` (FastAPI) pushing events to the browser; `web/index.html` with the caption bar (dark theme, large font, 2-line rolling window, font-size control, connection-status dot)
- [x] Wire STT + translation into the server; one command starts everything: `python -m src.server [--mic NAME | --wav FILE] [--no-translate]`, page at http://127.0.0.1:8765/
- Done when: captions and translation appear in the browser live while I speak
  - Verified 2026-12-01 with live Cartesia + real Ollama qwen3.5:4b, `say` audio streamed via --wav: a websocket client received partials, final and translations (0.25 s latency); headless Chrome screenshot shows 2-line source + 2-line translation, A-/A+ and status dot. PENDING USER: speak into the mic (`python -m src.server --mic "MacBook"`) and watch the page.
  - NOT verified: real mic through the server, font-size buttons by click, reconnect/status dot transitions in a browser (code paths exist, not exercised), multiple tabs, long sessions.

## Task 6: Display and Zoom test
- [ ] (Setup decided: PowerPoint slideshow in a window + Zoom whole-screen share; no native helper) Document in README how to run the page in a borderless always-on-top window at the bottom of the screen on macOS (Chrome app mode or similar), and how to share it via Zoom
- [ ] Test with Zoom screen share; check legibility at distance
- Done when: a second person on Zoom confirms they can read it

## Task 7: Hardening and rehearsal
- [ ] Reconnect/backoff for STT and LLM; clear status indicator; graceful behavior on mic loss
- [~] Per-slide keyterm switching: DROPPED (ink-2 cannot change keyterms mid-stream; user decision 2026-12-01)
- [ ] README: setup, run, troubleshooting, fallback plan (Zoom built-in captions), privacy note
- [ ] Full rehearsal per SPEC section 8 (done by me; you log issues)

## Open items (resolve in chat, record in docs/DECISIONS.md)
- ~~Source and target language~~ resolved: en -> zh-Hans
- ~~Translation LLM provider~~ resolved: local Ollama. Model still OPEN (decide at Task 4)
