# Skippy Voice Assistant

A fully local, Siri-style voice assistant with a sarcastic, arrogant-AI personality inspired by Skippy from the *Expeditionary Force* book series. Nothing leaves your machine.

**Pipeline:** wake word → speech-to-text → local LLM → text-to-speech

| Stage | Tool |
|---|---|
| Wake word | Whisper phrase matching by default; [openWakeWord](https://github.com/dscripka/openWakeWord) trained models optional |
| Speech to text | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`small.en`, GPU) |
| LLM | [Ollama](https://ollama.com) (default `llama3.1:8b`) |
| Text to speech | [Piper](https://github.com/rhasspy/piper) |

## Requirements

- Ubuntu 22.04 or 24.04
- NVIDIA GPU with 8 GB+ VRAM (developed for a Quadro RTX 4000) and a working driver
- A microphone and speakers
- Internet access during install (to download models)

## Quick start

```bash
git clone https://github.com/AMadTurtle/Skippy-AI-Voice-Assistant.git
cd Skippy-AI-Voice-Assistant
chmod +x install.sh
./install.sh            # add --service to start at login
~/skippy/run.sh
```

Say **"hey skippy"**, **"hey shithead"**, or just **"skippy"**, then talk. You can also say it all in one breath: *"hey skippy, what time is it?"*

Wake phrases work out of the box using Whisper, with no training. For lower idle load and fewer false triggers, train your own wake word models. See [`training/README.md`](training/README.md). Trained `.onnx` files placed in `wakewords/` are picked up automatically.

### Installer options

Override defaults with environment variables:

```bash
LLM_MODEL=qwen2.5:7b VOICE_NAME=en_US-lessac-high ./install.sh
```

If you change `VOICE_NAME`, also update `VOICE_PATH` near the top of `install.sh` to match that voice's folder in the [Piper voices repo](https://huggingface.co/rhasspy/piper-voices).

## Customizing

All settings live at the top of `skippy_assistant.py`:

- `SYSTEM_PROMPT` – the personality. Add a few example exchanges if the model's tone drifts.
- `LLM_MODEL` – any Ollama model that fits your VRAM.
- `WAKE_PHRASES` – phrases that wake it (Whisper mode). `WAKE_MATCH_THRESHOLD` controls how forgiving the matching is.
- `WAKE_MODE` – `auto` (trained models if present, else phrases), `phrases`, or `model`. `WAKE_THRESHOLD` is the sensitivity for trained models.
- `SILENCE_RMS` – raise or lower for your microphone.

## Troubleshooting

- **GPU Whisper fails:** confirm `nvidia-smi` works; the installer provides CUDA 12 cuBLAS/cuDNN through pip and `run.sh` sets the library path.
- **Out of VRAM:** switch Whisper to `base.en`, or use `device="cpu", compute_type="int8"`.
- **Wake phrase misses or false triggers:** the console prints `(heard: ...)` for each utterance in phrase mode. Add the way Whisper actually spelled it to `WAKE_PHRASES`, or adjust `WAKE_MATCH_THRESHOLD`. Bare "skippy" is the most false-trigger-prone phrase.
- **Wrong microphone:** run `python -m sounddevice` inside `~/skippy/venv` to list devices.
- **Piper flag errors:** the `piper-tts` CLI has changed between releases; adjust the `speak()` call in `skippy_assistant.py`.

## Roadmap

- Train and tune custom openWakeWord models from your own voice recordings (tools in `training/`)
- Tool calling (timers, weather, Home Assistant)
- In-process Piper for lower latency

## AI-assisted builds

See [`AGENTS.md`](AGENTS.md) and [`ai-manifest.json`](ai-manifest.json) if you want an AI coding assistant to set this up or extend it for you.

## Notes

This project is an unofficial fan project and is not affiliated with Craig Alanson or the *Expeditionary Force* series. The personality is described in original words; no book text is included. Do not clone an audiobook narrator's voice without permission; use stock or original designed voices.

## License

MIT. See [LICENSE](LICENSE). Third-party models and voices (Ollama models, Whisper, Piper voices) carry their own licenses.
