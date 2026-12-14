"""
Local voice assistant starter: wake word -> Whisper -> Ollama -> Piper.

Setup (once):
  pip install openwakeword faster-whisper ollama sounddevice soundfile numpy piper-tts
  ollama pull llama3.1:8b
  python -c "import openwakeword; openwakeword.utils.download_models()"
  # Download a Piper voice (.onnx + .onnx.json) from the Piper voices repo,
  # then set PIPER_VOICE below.

Faster-whisper on GPU also needs the CUDA 12 cuBLAS + cuDNN libraries installed.
"""

import re
import subprocess
import tempfile
import time

import numpy as np
import ollama
import openwakeword
import sounddevice as sd
import soundfile as sf
from faster_whisper import WhisperModel
from openwakeword.model import Model as WakeModel

# ---------- config ----------
WAKE_MODEL = "hey_jarvis"          # placeholder; train a custom "hey skippy" later
WAKE_THRESHOLD = 0.5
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

# ---------- models ----------
print("Loading models...")
openwakeword.utils.download_models()
wake = WakeModel(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
stt = WhisperModel("small.en", device="cuda", compute_type="float16")
history = []


# ---------- audio helpers ----------
def wait_for_wake_word():
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        blocksize=FRAME) as stream:
        while True:
            frame, _ = stream.read(FRAME)
            scores = wake.predict(frame[:, 0])
            if max(scores.values()) > WAKE_THRESHOLD:
                wake.reset()
                return


def record_until_silence():
    chunks, quiet_since, start = [], None, time.time()
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        blocksize=FRAME) as stream:
        while time.time() - start < MAX_RECORD_SECONDS:
            frame, _ = stream.read(FRAME)
            chunks.append(frame[:, 0].copy())
            rms = np.sqrt(np.mean(frame.astype(np.float32) ** 2))
            if rms < SILENCE_RMS:
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since > SILENCE_SECONDS:
                    break
            else:
                quiet_since = None
    return np.concatenate(chunks)


def transcribe(audio_int16):
    audio = audio_int16.astype(np.float32) / 32768.0
    segments, _ = stt.transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text.strip() for s in segments).strip()


def speak(text):
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        subprocess.run(["piper", "--model", PIPER_VOICE, "--output_file", f.name],
                       input=text.encode(), check=True, capture_output=True)
        data, sr = sf.read(f.name)
        sd.play(data, sr)
        sd.wait()


# ---------- brain ----------
def reply_streaming(user_text):
    """Stream the LLM and speak each sentence as soon as it's complete."""
    history.append({"role": "user", "content": user_text})
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history[-MAX_HISTORY:]

    full, buffer = "", ""
    for chunk in ollama.chat(model=LLM_MODEL, messages=messages, stream=True):
        token = chunk["message"]["content"]
        full += token
        buffer += token
        parts = re.split(r"(?<=[.!?])\s+", buffer)
        for sentence in parts[:-1]:
            if sentence.strip():
                speak(sentence)
        buffer = parts[-1]
    if buffer.strip():
        speak(buffer)

    history.append({"role": "assistant", "content": full})


def main():
    print(f"Ready. Say the wake word ({WAKE_MODEL}).")
    while True:
        wait_for_wake_word()
        print("Listening...")
        text = transcribe(record_until_silence())
        if not text:
            continue
        print(f"You: {text}")
        reply_streaming(text)


if __name__ == "__main__":
    main()
