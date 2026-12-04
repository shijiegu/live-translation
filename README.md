# Live translation overlay

Live captions (Cartesia Ink-2) + translation (local Ollama) for a lecture.

## One-time setup
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then add CARTESIA_API_KEY
ollama pull qwen3.5:4b          # translation model (see config.yaml)
```

## Before each session
```bash
source .venv/bin/activate
ollama serve                    # skip if Ollama is already running
python -m src.keyterms          # optional: refresh keyterms from the deck (pptx_path in config.yaml)
python -m src.stt --list-devices   # optional: find your mic
```

## Terminal session
```bash
python -m src.translate                 # live mic -> captions + translation in the terminal
python -m src.translate --mic "MacBook" # pick a mic by index or name
python -m src.stt                       # captions only, no translation
```

## Browser session
```bash
python -m src.server                    # then open http://127.0.0.1:8765/
python -m src.server --mic "MacBook"    # pick a mic
python -m src.server --no-translate     # captions only (no Ollama needed)
```
Put the browser window at the bottom of the shared screen so it shows in Zoom and on the projector.

Test without speaking: add `--wav talk.wav` to any command above. Stop with Ctrl+C.

## Privacy
Audio goes to Cartesia. Translation runs locally; transcript text does not leave the machine. Tell attendees.
