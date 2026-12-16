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

## Integrations: let Skippy see and control your network

Skippy can talk to apps on your network, such as **Jellyfin** and **NetHub**. While the assistant runs, open **<http://localhost:8765/>** to set them up:

1. **Enable** an integration, enter its URL and credentials, and press **Save & test connection**.
2. Leave **Allow control** off for a read-only Skippy (search, "what's playing?", status). Turn it on to let him act (play, pause, volume, send commands).
3. Ask out loud: *"Hey Skippy, what's new on Jellyfin?"*, *"Play Arrival in the living room."*, *"Queue up Dune next."*, *"Add the next three episodes of Severance to the bedroom TV."*

Changes apply immediately, with no restart.

| Integration | What Skippy can do |
|---|---|
| **Jellyfin** | Search your library, list what was added recently, say what's playing, list players. With control: play something on a chosen device, **queue things up** (next, or at the end; a show queues its next episodes, an album its tracks), pause/resume/stop/skip, set volume. Also reads back what's queued. Needs an API key (Jellyfin Dashboard > API Keys). |
| **Spotify** | Search, say what's playing, list devices, playlists and the queue. With control: play a track, album, artist or playlist on a chosen device, **queue** things (Spotify only lets you append to the end), pause/skip, volume, shuffle/repeat. Needs **Spotify Premium** for playback control. |
| **IR remotes** | Control TVs and similar gear through ESP32 IR blasters (firmware in [`firmware/esp32-ir/`](firmware/esp32-ir/README.md)). You define transmitters, devices and commands; **Learn from remote** captures a code by pointing a remote at the ESP32. "Turn on the living room TV", "volume up five times". |
| **NetHub / any REST app** | You define the actions on the page: a name, what it does, the HTTP method, a path (with `{placeholders}` Skippy fills in), and an optional query or JSON body. Supports bearer, custom-header and basic auth. |

**Spotify setup**

1. At <https://developer.spotify.com/dashboard> create an app. Add the redirect URI shown on Skippy's Spotify card (it looks like `http://127.0.0.1:8765/spotify/callback`; Spotify requires `127.0.0.1`, not `localhost`).
2. Paste the app's **Client ID** into Skippy's page (no client secret is needed; it uses PKCE), then press **Connect Spotify** and approve.
3. On a headless server, forward the port first: `ssh -L 8765:127.0.0.1:8765 user@server`, then open the page locally.

**IR setup**: build and flash an ESP32 (see the firmware README), add it as a transmitter on the **IR remotes** card, add a device, then learn or enter each command. The firmware is a first draft that has not been compiled or run on hardware yet.

**Safety**

- The page listens on `127.0.0.1` only. To reach it from another machine, set `web.host` and `web.token` in the config file; without a token it refuses to start on a network address.
- API keys are stored in `~/.config/skippy/integrations.json` (owner-only permissions, outside the repo) and are never sent back to the browser.
- Anything that changes something is hidden unless **Allow control** is on. For risky actions, tick **Ask me to say "yes" out loud first**; the assistant itself enforces that, not the AI model.
- Skippy can only call what you've configured: fixed base URLs, with request values encoded so they can't redirect a call elsewhere.

Add your own apps with **+ Add another custom REST app**. Run the tests with `python -m unittest discover -s tests -v`.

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
- More integrations (Home Assistant, Pi-hole, Proxmox, ...) using the same framework

## AI-assisted builds

See [`AGENTS.md`](AGENTS.md) and [`ai-manifest.json`](ai-manifest.json) if you want an AI coding assistant to set this up or extend it for you.

## Notes

This project is an unofficial fan project and is not affiliated with Craig Alanson or the *Expeditionary Force* series. The personality is described in original words; no book text is included. Do not clone an audiobook narrator's voice without permission; use stock or original designed voices.

## License

MIT. See [LICENSE](LICENSE). Third-party models and voices (Ollama models, Whisper, Piper voices) carry their own licenses.
