# Training custom wake words

The assistant works **today** without any training: by default it listens for "hey skippy", "hey shithead", and "skippy" using Whisper (`WAKE_MODE = "phrases"` behavior). Training your own [openWakeWord](https://github.com/dscripka/openWakeWord) models is an upgrade, and it gets you:

- much lower GPU/CPU use while idle (Whisper isn't transcribing every sound),
- faster, more reliable triggering,
- a model that has learned *your* voice and room.

When `.onnx` models are present in `wakewords/`, the assistant switches to them automatically (`WAKE_MODE = "auto"`). Delete them to go back to Whisper phrase matching.

## The plan

1. **Record your voice** (this repo provides the tool).
2. **Train one model per phrase** with openWakeWord's official training workflow.
3. **Drop the `.onnx` files into `wakewords/`**, restart, and check for false triggers.
4. **Collect misses and false triggers, retrain.** This loop is what "learning" means in practice.

## 1. Record your voice

Run inside the project's virtualenv (`source ~/skippy/venv/bin/activate`):

```bash
python training/record_samples.py                  # 20 takes of each phrase
python training/record_samples.py --takes 40       # more is better
python training/record_samples.py --negatives 10   # 10 min of normal room audio
```

Tips:
- Vary distance, volume, speed, mood, and background noise (TV, fan, music).
- For negatives, talk normally and include words that sound similar to the phrases. These are what cause false triggers.
- Use the same microphone you'll use for the assistant.

Recordings land in `training/recordings/` (git-ignored; they're your voice).

## 2. Train

openWakeWord ships an automated training workflow (a notebook and a training script) that generates thousands of synthetic examples of a phrase with text-to-speech, mixes in noise and negative speech, and trains a small classifier on top of its audio embeddings. Use the instructions in the openWakeWord repo, since the exact commands and config keys change between versions: <https://github.com/dscripka/openWakeWord> (see its training documentation).

Things that apply to this project:

- **Train one model per phrase**: `hey_skippy`, `hey_shithead`, `skippy`.
- **Phrase quality matters.** Longer, distinctive phrases train better and false-trigger less. Single short words like bare "skippy" are the hardest: expect more false triggers on it, and consider raising `WAKE_THRESHOLD`.
- **Add your recordings.** Use your `training/recordings/<phrase>/` takes as extra real-voice positives and `training/recordings/negatives/` as extra negatives, if the training workflow you use supports custom clips. At minimum, keep some held back to test with.
- **Training needs a GPU environment** and downloads several GB of datasets on first use. Run it in its own virtualenv, separate from `~/skippy/venv`.
- **Sample rate:** openWakeWord expects 16 kHz mono audio, which the recording tool already produces.

Community tools exist that wrap training for local use (for example [openwakeword-train](https://github.com/kinder85/openwakeword-train), which trains one phrase per run). I haven't tested any of them, so check that a tool is maintained and compatible with your openWakeWord version before relying on it.

## 3. Install the models

Copy each trained `.onnx` into `wakewords/` (create the folder next to `skippy_assistant.py` if needed; in the installed copy that's `~/skippy/wakewords/`):

```bash
mkdir -p ~/skippy/wakewords
cp hey_skippy.onnx hey_shithead.onnx skippy.onnx ~/skippy/wakewords/
~/skippy/run.sh
```

The startup line should say `Trained wake word models loaded: ...`. When one fires, the console prints `(wake: <model> <score>)` so you can see the confidence.

## 4. Tune and retrain

- **Too many false triggers:** raise `WAKE_THRESHOLD` (try 0.6, 0.7). If it persists, add the offending audio as negatives and retrain.
- **Misses:** lower `WAKE_THRESHOLD` (try 0.4), and add more varied recordings of your voice.
- Test with real use for a few days; keep notes on what falsely triggered it.

Trained models are git-ignored by default (`*.onnx` in `.gitignore`) because they're tied to your voice and hardware. Remove that line if you want to publish yours.
