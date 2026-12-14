"""
Record your own voice for wake word training and testing.

Synthetic (text-to-speech) training data teaches a model what the phrase sounds like
in general. Recordings of YOU, in YOUR room, on YOUR microphone teach it what it will
actually hear, and give you real audio to test false triggers against.

Run inside the project's virtualenv:

  python training/record_samples.py                 # 20 takes of each default phrase
  python training/record_samples.py --takes 40
  python training/record_samples.py --phrase "hey skippy" --takes 30
  python training/record_samples.py --negatives 10  # 10 minutes of normal background audio

Output (16 kHz mono WAV, what openWakeWord expects):
  training/recordings/<phrase>/take_001.wav ...
  training/recordings/negatives/chunk_001.wav ...
"""

import argparse
import re
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

SAMPLE_RATE = 16000
DEFAULT_PHRASES = ["hey skippy", "hey shithead", "skippy"]
OUT = Path(__file__).parent / "recordings"


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def record(seconds):
    audio = sd.rec(int(seconds * SAMPLE_RATE), samplerate=SAMPLE_RATE,
                   channels=1, dtype="int16")
    sd.wait()
    return audio[:, 0]


def next_index(folder, prefix):
    existing = [int(m.group(1)) for p in folder.glob(f"{prefix}_*.wav")
                if (m := re.search(r"_(\d+)\.wav$", p.name))]
    return max(existing, default=0) + 1


def record_phrase(phrase, takes, seconds):
    folder = OUT / slug(phrase)
    folder.mkdir(parents=True, exist_ok=True)
    print(f'\n=== "{phrase}" ({takes} takes, {seconds:.1f}s each) ===')
    print("Vary it: close and far from the mic, fast and slow, loud and quiet,")
    print("tired voice, excited voice, with the TV or a fan on for some takes.")
    for i in range(takes):
        index = next_index(folder, "take")
        input(f"[{i + 1}/{takes}] Press Enter, then say: {phrase!r} ")
        audio = record(seconds)
        peak = int(np.abs(audio).max())
        if peak < 500:
            print("  That was very quiet; check your mic. Saved anyway.")
        sf.write(folder / f"take_{index:03d}.wav", audio, SAMPLE_RATE)


def record_negatives(minutes):
    """Normal room audio that should NOT trigger the assistant."""
    folder = OUT / "negatives"
    folder.mkdir(parents=True, exist_ok=True)
    chunk_seconds = 30
    chunks = int(minutes * 60 / chunk_seconds)
    print(f"\n=== Negatives: {minutes} minutes in {chunk_seconds}s chunks ===")
    print("Do normal things: talk, watch TV, play music, type, run the dishwasher.")
    print("Talk about anything EXCEPT the wake phrases. Include words that sound")
    print("similar (skip, skippy-like names, 'hey' to other people).")
    input("Press Enter to start (Ctrl+C to stop early) ")
    try:
        for i in range(chunks):
            index = next_index(folder, "chunk")
            audio = record(chunk_seconds)
            sf.write(folder / f"chunk_{index:03d}.wav", audio, SAMPLE_RATE)
            print(f"  saved chunk {i + 1}/{chunks}")
            time.sleep(0.05)
    except KeyboardInterrupt:
        print("\nStopped early; saved chunks are kept.")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phrase", action="append",
                        help="phrase to record (repeatable); default: all three")
    parser.add_argument("--takes", type=int, default=20, help="takes per phrase")
    parser.add_argument("--seconds", type=float, default=2.0, help="length of each take")
    parser.add_argument("--negatives", type=float, metavar="MINUTES",
                        help="record background audio instead of phrases")
    args = parser.parse_args()

    if args.negatives:
        record_negatives(args.negatives)
        return
    for phrase in args.phrase or DEFAULT_PHRASES:
        record_phrase(phrase, args.takes, args.seconds)
    print(f"\nDone. Files are in {OUT}")


if __name__ == "__main__":
    main()
