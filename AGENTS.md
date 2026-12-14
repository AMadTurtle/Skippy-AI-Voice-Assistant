# AGENTS.md

Instructions for AI coding assistants (and humans) building, running, or extending this project. A machine-readable version is in `ai-manifest.json`.

## What this project is

A local voice assistant: wake word → faster-whisper STT → Ollama LLM → Piper TTS, with a sarcastic "Skippy" persona. Single-file app (`skippy_assistant.py`) plus an Ubuntu installer (`install.sh`).

## Repository map

| Path | Purpose |
|---|---|
| `skippy_assistant.py` | The whole assistant. Config constants are at the top. |
| `install.sh` | Ubuntu installer: apt packages, Ollama, venv, models, Piper voice, `run.sh`, optional systemd user service. |
| `requirements.txt` | Python dependencies (mirrors what `install.sh` pip-installs). |
| `ai-manifest.json` | Structured build/run metadata for tools and agents. |
| `training/` | `record_samples.py` (record your own voice for wake word training/testing) and `README.md` (training guide). |
| `wakewords/` | Created by the installer; trained openWakeWord `.onnx` models go here (git-ignored). |

## Build and run

Target: Ubuntu 22.04/24.04, NVIDIA GPU (8 GB+ VRAM), working NVIDIA driver, mic and speakers.

```bash
chmod +x install.sh
./install.sh            # or ./install.sh --service
~/skippy/run.sh
```

Do not run the installer as root; it calls `sudo` where needed. It installs to `~/skippy` (override with `INSTALL_DIR`).

## Configuration

Edit constants at the top of `skippy_assistant.py`, or override installer defaults via environment variables: `INSTALL_DIR`, `LLM_MODEL`, `VOICE_NAME`. If `VOICE_NAME` changes, `VOICE_PATH` in `install.sh` must match the voice's folder in the rhasspy/piper-voices repo.

## Conventions and constraints

- Keep the app dependency-light and local-first. Do not add cloud services as required dependencies.
- Replies are spoken aloud: the system prompt forbids lists, markdown, emojis, and stage directions. Preserve that when editing the persona.
- Persona must be written in original words. Do not paste text from the *Expeditionary Force* books.
- Do not add voice cloning of real people (including audiobook narrators).
- Wake phrases live in `WAKE_PHRASES`; keep matching fuzzy (Whisper splits and mangles names). Do not remove the user's chosen phrases.
- Stream LLM output and speak per sentence to keep latency low.
- Keep GPU memory within 8 GB: roughly 5 GB for an 8B Q4 model plus 1-2 GB for Whisper `small.en`.

## Known limitations and likely tasks

1. Default wake detection is Whisper phrase matching (`WAKE_PHRASES`: "hey skippy", "hey shithead", "skippy"). It transcribes every utterance, so idle load is higher and mishearings need fuzzy matching. Trained openWakeWord models in `wakewords/` are used automatically when present (`WAKE_MODE = "auto"`). Training itself is not automated here; see `training/README.md`.
2. `speak()` launches the `piper` CLI per sentence; load the voice in-process to cut latency.
3. No tool calling yet (timers, weather, Home Assistant). Add via Ollama tool-calling with a small tool set.
4. Silence detection is a simple RMS threshold; consider a VAD.
5. The `piper-tts` CLI flags vary by release; verify `--output_file` against the installed version.

## Verification checklist

- `nvidia-smi` shows the GPU.
- `curl -s http://127.0.0.1:11434/api/tags` lists the pulled model.
- `~/skippy/run.sh` prints "Ready." and responds to the wake word.
- `python -m sounddevice` (inside `~/skippy/venv`) lists the intended mic.
