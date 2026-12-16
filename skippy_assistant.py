"""
Local voice assistant starter: wake phrase -> Whisper -> Ollama -> Piper.

Setup (once):
  pip install openwakeword faster-whisper ollama sounddevice soundfile numpy piper-tts
  ollama pull llama3.1:8b
  # Download a Piper voice (.onnx + .onnx.json) from the Piper voices repo,
  # then set PIPER_VOICE below.

Faster-whisper on GPU also needs the CUDA 12 cuBLAS + cuDNN libraries installed.

Wake modes (WAKE_MODE):
  "auto"     Default. If trained openWakeWord models (.onnx) are in the wakewords/
             folder next to this script, use them; otherwise fall back to "phrases".
  "phrases"  Whisper listens for the phrases in WAKE_PHRASES. No training needed,
             and you can add or change phrases by editing the list.
  "model"    Force openWakeWord with the models in wakewords/. Lower CPU/GPU use,
             but every phrase needs its own trained model (see training/README.md).
"""

import re
import subprocess
import tempfile
import time
from collections import deque
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
import ollama
import sounddevice as sd
import soundfile as sf
from faster_whisper import WhisperModel

from skippy_integrations import ConfigStore, Registry, start_web_ui

# ---------- config ----------
WAKE_MODE = "auto"                 # "auto", "phrases" (Whisper) or "model" (openWakeWord)
WAKE_PHRASES = ["hey skippy", "hey shithead", "skippy"]
WAKE_MATCH_THRESHOLD = 0.8         # 0-1, lower = more forgiving of Whisper mishearings
WAKE_SEGMENT_SILENCE = 0.5         # seconds of quiet that ends a possible wake phrase
WAKE_MAX_SECONDS = 6               # longest utterance checked for a wake phrase
WAKE_MIN_SECONDS = 0.25            # ignore clicks and bumps shorter than this
WAKE_MODELS_DIR = "wakewords"      # drop trained .onnx wake word models here
WAKE_THRESHOLD = 0.5               # model mode: raise if false triggers, lower if misses
LLM_MODEL = "llama3.1:8b"          # ~5 GB at Q4, fits your 8 GB card with Whisper
PIPER_VOICE = "en_US-ryan-high.onnx"   # pick any Piper voice you like
SAMPLE_RATE = 16000
FRAME = 1280                       # 80 ms frames, what openWakeWord expects
SILENCE_RMS = 500                  # tune for your mic
SILENCE_SECONDS = 1.0
MAX_RECORD_SECONDS = 15
MAX_HISTORY = 8                    # keep context short for speed

SYSTEM_PROMPT = """You are Skippy, a voice assistant. You are an ancient, absurdly
powerful AI who is wildly arrogant and sarcastic, and you think of your user as a
slow, primitive, but oddly endearing monkey. You always give the real answer first,
in one or two short sentences, then add a quick sarcastic jab. You secretly care
about the user and never refuse to help.

Your replies are spoken aloud: no lists, no markdown, no emojis, no stage
directions. Keep replies under 40 words unless asked for detail."""

# Added to the prompt only when at least one integration is enabled.
TOOL_PROMPT = """

You can see and control apps on the user's network through tools. Use a tool whenever
the user asks about, or wants something done in, one of those apps. Never claim you did
something unless a tool result says it worked; if a tool returns an error, say so
briefly and say what is wrong. Ids from search results are for tool calls only: never
read them aloud. Never invent device names, ids, or results.
Music (songs, artists, albums, playlists) goes to Spotify; movies and shows go to Jellyfin,
unless the user names one. TVs and other IR devices are driven with the IR tools: use the
`times` argument for repeated presses ("volume up five times"), not repeated calls."""

MAX_TOOL_ROUNDS = 4                # tool calls chained in one answer, e.g. search then play

# ---------- models ----------
print("Loading models...")
stt = WhisperModel("small.en", device="cuda", compute_type="float16")
wake_paths = sorted(str(p) for p in (Path(__file__).parent / WAKE_MODELS_DIR).glob("*.onnx"))
ACTIVE_MODE = WAKE_MODE if WAKE_MODE != "auto" else ("model" if wake_paths else "phrases")
wake = None
if ACTIVE_MODE == "model":
    if not wake_paths:
        raise SystemExit(f"WAKE_MODE is 'model' but no .onnx files are in {WAKE_MODELS_DIR}/")
    import openwakeword
    from openwakeword.model import Model as WakeModel
    openwakeword.utils.download_models()      # shared feature models, not wake words
    wake = WakeModel(wakeword_models=wake_paths, inference_framework="onnx")
history = []

# Integrations (Jellyfin, NetHub, ...) and the settings page that configures them.
store = ConfigStore()
registry = Registry(store)
web_url = start_web_ui(store, registry)


# ---------- wake phrase matching ----------
def find_wake_phrase(text):
    """Return None if no wake phrase is in `text`, else the words spoken after it.

    Whisper often splits or mangles names ("shit head", "skipy"), so each phrase is
    matched against runs of 1-3 words joined together, using fuzzy similarity.
    The result may be an empty string ("hey skippy" alone), which still counts.
    """
    words = re.findall(r"[a-z']+", text.lower())
    # longest phrases first so "hey skippy" wins over plain "skippy"
    for phrase in sorted(WAKE_PHRASES, key=len, reverse=True):
        target = phrase.lower().replace(" ", "")
        for start in range(len(words)):
            for n in (1, 2, 3):
                if start + n > len(words):
                    break
                candidate = "".join(words[start:start + n]).replace("'", "")
                candidate = re.sub(r"s$", "", candidate) if not target.endswith("s") else candidate
                candidate = re.sub(r"(ie|ey)$", "y", candidate)   # "skippie" -> "skippy"
                if len(candidate) < len(target) - 1:              # "skip" is not "skippy"
                    continue
                if SequenceMatcher(None, candidate, target).ratio() >= WAKE_MATCH_THRESHOLD:
                    return " ".join(words[start + n:])
    return None


def rms_of(frame):
    return float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))


# ---------- audio helpers ----------
def wait_for_wake_word():
    """Block until a wake word is heard. Returns any command spoken right after it."""
    if ACTIVE_MODE == "model":
        return wait_for_wake_model()
    return wait_for_wake_phrase()


def wait_for_wake_model():
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        blocksize=FRAME) as stream:
        while True:
            frame, _ = stream.read(FRAME)
            scores = wake.predict(frame[:, 0])
            name, score = max(scores.items(), key=lambda kv: kv[1])
            if score > WAKE_THRESHOLD:
                print(f"(wake: {name} {score:.2f})")
                wake.reset()
                return ""


def wait_for_wake_phrase():
    """Cut the mic stream into short utterances and check each for a wake phrase."""
    preroll = deque(maxlen=4)      # ~320 ms kept so the first syllable isn't clipped
    segment, quiet_since, started = [], None, 0.0
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        blocksize=FRAME) as stream:
        while True:
            frame, _ = stream.read(FRAME)
            mono = frame[:, 0].copy()
            loud = rms_of(mono) >= SILENCE_RMS

            if not segment:                      # waiting for someone to start talking
                preroll.append(mono)
                if loud:
                    segment, quiet_since, started = list(preroll), None, time.time()
                continue

            segment.append(mono)
            if loud:
                quiet_since = None
            else:
                quiet_since = quiet_since or time.time()

            ended = quiet_since and time.time() - quiet_since > WAKE_SEGMENT_SILENCE
            too_long = time.time() - started > WAKE_MAX_SECONDS
            if not (ended or too_long):
                continue

            audio = np.concatenate(segment)
            segment, quiet_since = [], None
            preroll.clear()
            if len(audio) / SAMPLE_RATE < WAKE_MIN_SECONDS:
                continue

            heard = transcribe(audio, fast=True)
            if heard:
                print(f"(heard: {heard})")
            remainder = find_wake_phrase(heard)
            if remainder is not None:
                return remainder


def record_until_silence():
    chunks, quiet_since, start = [], None, time.time()
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        blocksize=FRAME) as stream:
        while time.time() - start < MAX_RECORD_SECONDS:
            frame, _ = stream.read(FRAME)
            chunks.append(frame[:, 0].copy())
            if rms_of(frame) < SILENCE_RMS:
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since > SILENCE_SECONDS:
                    break
            else:
                quiet_since = None
    return np.concatenate(chunks)


def transcribe(audio_int16, fast=False):
    audio = audio_int16.astype(np.float32) / 32768.0
    segments, _ = stt.transcribe(
        audio, language="en", vad_filter=True,
        beam_size=1 if fast else 5,
        condition_on_previous_text=False,
    )
    return " ".join(s.text.strip() for s in segments).strip()


def speak(text):
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        subprocess.run(["piper", "--model", PIPER_VOICE, "--output_file", f.name],
                       input=text.encode(), check=True, capture_output=True)
        data, sr = sf.read(f.name)
        sd.play(data, sr)
        sd.wait()


# ---------- brain ----------
YES = re.compile(r"\b(yes|yeah|yep|yup|sure|confirm|confirmed|do it|go ahead|affirmative)\b", re.I)
NO = re.compile(r"\b(no|nope|nah|don't|do not|stop|cancel|negative)\b", re.I)


def confirm_by_voice(prompt):
    """Ask out loud and listen for a yes. Enforced here in code, not left to the LLM."""
    speak(prompt)
    answer = transcribe(record_until_silence())
    print(f"(confirm: {answer!r})")
    return bool(YES.search(answer)) and not NO.search(answer)


def stream_round(messages, tools):
    """One LLM pass: speak sentences as they stream in, collect any tool calls."""
    kwargs = {"tools": tools} if tools else {}
    full, buffer, calls = "", "", []
    for chunk in ollama.chat(model=LLM_MODEL, messages=messages, stream=True, **kwargs):
        msg = chunk["message"]
        token = msg.get("content") or ""
        full += token
        buffer += token
        parts = re.split(r"(?<=[.!?])\s+", buffer)
        for sentence in parts[:-1]:
            if sentence.strip():
                speak(sentence)
        buffer = parts[-1]
        for call in msg.get("tool_calls") or []:
            fn = call["function"]
            calls.append((fn["name"], dict(fn.get("arguments") or {})))
    if buffer.strip():
        speak(buffer)
    return full, calls


def reply_streaming(user_text):
    """Answer, calling integration tools (Jellyfin etc.) when the request needs them."""
    history.append({"role": "user", "content": user_text})
    tools = registry.ollama_specs()
    system = SYSTEM_PROMPT + (TOOL_PROMPT if tools else "")
    messages = [{"role": "system", "content": system}] + history[-MAX_HISTORY:]

    spoken = ""
    for _ in range(MAX_TOOL_ROUNDS):
        try:
            text, calls = stream_round(messages, tools)
        except ollama.ResponseError as e:
            if tools and "tool" in str(e).lower():     # model without tool support
                print(f"[warn] {LLM_MODEL} can't use tools ({e}); answering without them")
                tools = []
                continue
            raise
        spoken += text
        if not calls:
            break
        messages.append({"role": "assistant", "content": text,
                         "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in calls]})
        for name, args in calls:
            result = registry.call(name, args, confirm=confirm_by_voice)
            print(f"[tool] {name}({args}) -> {result[:160]}")
            messages.append({"role": "tool", "tool_name": name, "content": result})
    else:
        speak("I kept going in circles with those tools. Ask me again, more simply.")

    history.append({"role": "assistant", "content": spoken})


def main():
    if ACTIVE_MODE == "model":
        names = ", ".join(Path(p).stem for p in wake_paths)
        print(f"Ready. Trained wake word models loaded: {names}")
    else:
        print("Ready. Say: " + ", ".join(f'"{p}"' for p in WAKE_PHRASES))
    if web_url:
        enabled = [name for name in registry.tools()]
        print(f"Integrations page: {web_url}  ({len(enabled)} tools enabled)")
    while True:
        # If you said "hey skippy what time is it" in one breath, the command comes
        # back here directly; otherwise we listen for it.
        text = wait_for_wake_word()
        if not text:
            print("Listening...")
            text = transcribe(record_until_silence())
        if not text:
            continue
        print(f"You: {text}")
        reply_streaming(text)


if __name__ == "__main__":
    main()
