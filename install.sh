#!/usr/bin/env bash
# Installer for the local Skippy voice assistant on Ubuntu (22.04 / 24.04).
# Put this file next to skippy_assistant.py, then run:
#   chmod +x install.sh && ./install.sh            # install
#   ./install.sh --service                         # install + start at login
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$HOME/skippy}"
LLM_MODEL="${LLM_MODEL:-llama3.1:8b}"
VOICE_NAME="${VOICE_NAME:-en_US-ryan-high}"
VOICE_PATH="en/en_US/ryan/high"   # matches VOICE_NAME in the Piper voices repo
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WANT_SERVICE=0
[[ "${1:-}" == "--service" ]] && WANT_SERVICE=1

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING: %s\033[0m\n' "$*"; }
die() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] && die "Run as your normal user, not root. The script uses sudo where needed."
[[ -d "$SRC_DIR/skippy_integrations" ]] || die "skippy_integrations/ must be in the same folder as install.sh"
[[ -f "$SRC_DIR/skippy_assistant.py" ]] || die "skippy_assistant.py must be in the same folder as install.sh"
grep -qi ubuntu /etc/os-release || warn "This is not Ubuntu; continuing anyway, but apt steps may fail."

# 1. System packages
say "Installing system packages"
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip portaudio19-dev \
    libsndfile1 ffmpeg curl ca-certificates

# 2. NVIDIA driver check
say "Checking NVIDIA GPU"
if command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
else
    warn "nvidia-smi not working. Install the driver first:"
    warn "  sudo ubuntu-drivers install && sudo reboot"
    warn "Then re-run this installer. Continuing; GPU Whisper will fail until the driver works."
fi

# 3. Ollama + model
say "Installing Ollama"
if ! command -v ollama >/dev/null; then
    curl -fsSL https://ollama.com/install.sh | sh
fi
sudo systemctl enable --now ollama 2>/dev/null || true
for _ in {1..20}; do
    curl -fs http://127.0.0.1:11434/api/tags >/dev/null && break
    sleep 1
done
say "Pulling model: $LLM_MODEL"
ollama pull "$LLM_MODEL"

# 4. Python environment
say "Creating Python environment in $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
python3 -m venv "$INSTALL_DIR/venv"
# shellcheck disable=SC1091
source "$INSTALL_DIR/venv/bin/activate"
pip install --upgrade pip wheel
pip install numpy sounddevice soundfile ollama onnxruntime \
    openwakeword faster-whisper piper-tts \
    nvidia-cublas-cu12 nvidia-cudnn-cu12

# 5. Piper voice
say "Downloading Piper voice: $VOICE_NAME"
mkdir -p "$INSTALL_DIR/voices"
BASE="https://huggingface.co/rhasspy/piper-voices/resolve/main/$VOICE_PATH"
for ext in onnx onnx.json; do
    [[ -f "$INSTALL_DIR/voices/$VOICE_NAME.$ext" ]] || \
        curl -fL "$BASE/$VOICE_NAME.$ext" -o "$INSTALL_DIR/voices/$VOICE_NAME.$ext"
done

# 6. Wake word models
say "Downloading openWakeWord feature models (used once you add trained wake words)"
python -c "import openwakeword; openwakeword.utils.download_models()"

# 7. Install the assistant and point it at the voice file
say "Installing assistant script"
cp "$SRC_DIR/skippy_assistant.py" "$INSTALL_DIR/skippy_assistant.py"
rm -rf "$INSTALL_DIR/skippy_integrations"
cp -r "$SRC_DIR/skippy_integrations" "$INSTALL_DIR/skippy_integrations"
mkdir -p "$INSTALL_DIR/wakewords"   # drop trained .onnx wake word models here
sed -i "s|^PIPER_VOICE = .*|PIPER_VOICE = \"$INSTALL_DIR/voices/$VOICE_NAME.onnx\"|" \
    "$INSTALL_DIR/skippy_assistant.py"
sed -i "s|^LLM_MODEL = \"[^\"]*\"|LLM_MODEL = \"$LLM_MODEL\"|" \
    "$INSTALL_DIR/skippy_assistant.py"

# 8. Launcher (adds the pip-installed CUDA libs to the library path)
cat > "$INSTALL_DIR/run.sh" <<EOF
#!/usr/bin/env bash
source "$INSTALL_DIR/venv/bin/activate"
CUDA_LIBS=\$(python - <<'PY'
import nvidia.cublas.lib, nvidia.cudnn.lib
print(list(nvidia.cublas.lib.__path__)[0] + ":" + list(nvidia.cudnn.lib.__path__)[0])
PY
)
export LD_LIBRARY_PATH="\$CUDA_LIBS:\${LD_LIBRARY_PATH:-}"
exec python "$INSTALL_DIR/skippy_assistant.py"
EOF
chmod +x "$INSTALL_DIR/run.sh"

# 9. Optional: start at login via a systemd user service
if [[ $WANT_SERVICE -eq 1 ]]; then
    say "Setting up systemd user service"
    mkdir -p "$HOME/.config/systemd/user"
    cat > "$HOME/.config/systemd/user/skippy.service" <<EOF
[Unit]
Description=Skippy voice assistant
After=sound.target network.target

[Service]
ExecStart=$INSTALL_DIR/run.sh
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now skippy.service
    echo "Service started. Logs: journalctl --user -u skippy -f"
fi

say "Done!"
echo "Run it with:  $INSTALL_DIR/run.sh"
echo "Say: \"hey skippy\", \"hey shithead\", or \"skippy\", then talk."
echo "Integrations (Jellyfin, NetHub, ...): open http://localhost:8765/ while the assistant is running."
echo "To train custom wake word models, see training/README.md"
