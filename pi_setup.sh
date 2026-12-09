#!/usr/bin/env bash
# Omega-7 Servo Skull — Raspberry Pi 5 setup script
# Run once after a fresh Raspberry Pi OS (64-bit) install.
# Usage: bash pi_setup.sh

set -e

echo "=== Omega-7 Pi 5 Setup ==="

# Load credentials from .env safely without shell-evaluating values (no `source`).
# Only valid POSIX shell identifiers are exported; quotes are stripped literally.
ENV_FILE="$HOME/Servoskull/.env"
if [ -f "$ENV_FILE" ]; then
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ""|\#*) continue ;;
        esac
        key="${line%%=*}"
        val="${line#*=}"
        if [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            val="${val%$'\r'}"
            if [[ ( "$val" == \"*\" && "$val" == *\" ) || ( "$val" == \'*\' && "$val" == *\' ) ]]; then
                val="${val:1:${#val}-2}"
            fi
            export "$key=$val"
        fi
    done < "$ENV_FILE"
    echo "    Loaded credentials from .env"
else
    echo "    WARNING: .env not found at $ENV_FILE — creating template .env for setup mode."
    install -m 600 /dev/null "$ENV_FILE"
fi

# ── 1. System packages ──────────────────────────────────────────────────────
echo "[1/5] Installing system dependencies..."
sudo apt-get update -q
sudo apt-get install -y \
    python3-pip \
    python3-venv \
    portaudio19-dev \
    espeak \
    git \
    libopenblas-dev \
    ffmpeg \
    python3-opencv \
    i2c-tools \
    network-manager \
    pipewire-alsa \
    pulseaudio-utils \
    liblgpio-dev \
    swig \
    python3-lgpio \
    python3-rpi.gpio \
    mame
# mame: the Apple IIe emulator for games/bardstale. It also needs the Apple IIe ROM
# sets (apple2e.zip, a2diskiing.zip, d2fdc.zip), which are not distributed with this
# repo: put them in ~/.mame/roms.


# Enable the SPI bus for the GC9A01 face display and the I2C bus for the VL53L1X
# proximity sensor (both no-ops if already on).
if command -v raspi-config >/dev/null 2>&1; then
    sudo raspi-config nonint do_spi 0
    sudo raspi-config nonint do_i2c 0
fi

# ── 2. Python virtual environment ──────────────────────────────────────────
echo "[2/5] Creating Python virtual environment..."
cd "$HOME/Servoskull"
python3 -m venv .venv
source .venv/bin/activate

# ── 3. Python dependencies ──────────────────────────────────────────────────
echo "[3/5] Installing Python packages..."
pip install --upgrade pip

# openWakeWord lists tflite-runtime as a hard dependency on Linux, but tflite-runtime
# ships no wheels for Python 3.13 (Debian trixie's default). We run wake-word inference
# through ONNX (models/servoskull.onnx), so install openWakeWord WITHOUT its deps and
# provide the ONNX runtime (plus openWakeWord's other real deps) ourselves.
pip install --no-deps openwakeword
pip install onnxruntime tqdm requests scikit-learn kaldi-native-fbank

# Install Raspberry Pi 5 GPIO compatibility module (rpi-lgpio)
echo "    Installing Pi 5 GPIO compatibility layer (rpi-lgpio)..."
pip install rpi-lgpio 2>/dev/null || echo "    (Note: rpi-lgpio build skipped — optional GPIO layer)"

# openwakeword is already installed above (--no-deps, ONNX-only). Filter its line out
# here so pip doesn't re-resolve its Linux-only tflite-runtime pin and fail. The line
# stays in requirements.txt because it installs fine on Mac/Windows (tflite is Linux-only).
grep -v '^openwakeword' requirements.txt | pip install -r /dev/stdin

# Optional hardware driver: VL53L1X time-of-flight sensor.
# proximity.py / camera.py gracefully fall back to motion detection if absent.
echo "    Checking optional VL53L1X proximity driver..."
CFLAGS="-Wno-error -Wno-implicit-function-declaration -Wno-incompatible-pointer-types" \
CXXFLAGS="-Wno-error" \
pip install --no-build-isolation VL53L1X 2>/dev/null || echo "    (Note: VL53L1X C-extension skipped — optional hardware sensor)"

# openWakeWord ships without model weights — fetch the shared feature extractors
# (melspectrogram + embedding) that every Model() needs, custom wake words included.
echo "    Downloading openWakeWord feature models..."
python3 -c "import openwakeword.utils as u; u.download_models()"

# ── 4. Piper voice model ───────────────────────────────────────────────────
echo "[4/5] Checking Piper voice model..."
MODEL_DIR="$HOME/Servoskull/models"
MODEL_FILE="$MODEL_DIR/en_GB-alan-medium.onnx"
MODEL_JSON="$MODEL_DIR/en_GB-alan-medium.onnx.json"

mkdir -p "$MODEL_DIR"

if [ ! -f "$MODEL_FILE" ]; then
    echo "    Downloading en_GB-alan-medium voice model (~60MB)..."
    BASE_URL="https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium"
    curl --proto '=https' --tlsv1.2 -fsSL -o "$MODEL_FILE" "${BASE_URL}/en_GB-alan-medium.onnx"
    curl --proto '=https' --tlsv1.2 -fsSL -o "$MODEL_JSON" "${BASE_URL}/en_GB-alan-medium.onnx.json"
    echo "    Download complete."
else
    echo "    Voice model already present, skipping."
fi

# ── 5. Install systemd service ────────────────────────────────────────────
echo "[5/6] Installing systemd service..."
# The second unit is hostnamed omega8 and runs from omega8.service; every other
# unit is omega7. (Choosing by the file's presence installed omega8 everywhere,
# since both unit files are in the repo.)
SERVICE_NAME="omega7.service"
if [ "$(hostname)" = "omega8" ] && [ -f "$HOME/Servoskull/omega8.service" ]; then
    SERVICE_NAME="omega8.service"
fi
SERVICE_SRC="$HOME/Servoskull/$SERVICE_NAME"
SERVICE_DST="/etc/systemd/system/$SERVICE_NAME"
USER_ID=$(id -u)

sudo cp "$SERVICE_SRC" "$SERVICE_DST"
sudo sed -i \
    -e "s|__USER__|$USER|g" \
    -e "s|__HOME__|$HOME|g" \
    -e "s|__UID__|$USER_ID|g" \
    "$SERVICE_DST"

# Install root-owned privileged control wrapper & tight sudoers rule (validated BEFORE install).
if [ -f "$HOME/Servoskull/scripts/omega7-ctl" ]; then
    sudo install -o root -g root -m 0755 "$HOME/Servoskull/scripts/omega7-ctl" /usr/local/sbin/omega7-ctl
    TMP_SUDOERS="$(mktemp)"
    printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/omega7-ctl *\n' "$USER" > "$TMP_SUDOERS"
    if sudo visudo -cf "$TMP_SUDOERS"; then
        sudo install -o root -g root -m 0440 "$TMP_SUDOERS" /etc/sudoers.d/omega7
    else
        echo "    ERROR: generated sudoers rule failed visudo validation; not installed." >&2
        rm -f "$TMP_SUDOERS"
        exit 1
    fi
    rm -f "$TMP_SUDOERS"
fi

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
echo "    Service $SERVICE_NAME enabled — starts automatically on every boot."
echo "    Start now: sudo systemctl start $SERVICE_NAME"
echo "    View logs: journalctl -u ${SERVICE_NAME%.service} -f"

# ── 6. Raspotify (local Spotify Connect daemon) ───────────────────────────
echo "[6/7] Installing Raspotify (local Spotify playback)..."
if command -v raspotify &>/dev/null || systemctl list-unit-files raspotify.service &>/dev/null 2>&1; then
    echo "    Raspotify already installed, skipping."
else
    RASPOTIFY_INSTALLER="$(mktemp)"
    if curl --proto '=https' --tlsv1.2 -fsSL -o "$RASPOTIFY_INSTALLER" https://dtcooper.github.io/raspotify/install.sh && [ -s "$RASPOTIFY_INSTALLER" ]; then
        sh "$RASPOTIFY_INSTALLER"
    else
        echo "    WARNING: Failed to download Raspotify installer over HTTPS; skipping." >&2
    fi
    rm -f "$RASPOTIFY_INSTALLER"
fi

RASPOTIFY_CONF="/etc/raspotify/conf"
if [ -f "$RASPOTIFY_CONF" ]; then
    # Set device name — replaces any existing (commented or not) DEVICE_NAME line
    sudo sed -i 's/^#\?DEVICE_NAME=.*/DEVICE_NAME="Omega-7"/' "$RASPOTIFY_CONF"
    # Enable high-quality bitrate
    sudo sed -i 's/^#\?BITRATE=.*/BITRATE="320"/' "$RASPOTIFY_CONF"
    # Render through PulseAudio rather than a fixed ALSA device, so music follows
    # the default sink: Omega-7's own speaker normally, or a Bluetooth speaker once
    # one is connected (core/bluetooth_ctrl.py points the default sink at it).
    if grep -q '^#\?LIBRESPOT_BACKEND=' "$RASPOTIFY_CONF"; then
        sudo sed -i 's/^#\?LIBRESPOT_BACKEND=.*/LIBRESPOT_BACKEND="pulseaudio"/' "$RASPOTIFY_CONF"
    else
        echo 'LIBRESPOT_BACKEND="pulseaudio"' | sudo tee -a "$RASPOTIFY_CONF" >/dev/null
    fi
    # Clear any fixed device pin — the PulseAudio default sink decides routing now.
    sudo sed -i 's/^#\?LIBRESPOT_DEVICE=.*/#LIBRESPOT_DEVICE=/' "$RASPOTIFY_CONF"
    echo "    Raspotify configured: device name = Omega-7, bitrate = 320kbps, backend = pulseaudio"

    if [ -n "$SPOTIFY_USERNAME" ] && [ -n "$SPOTIFY_PASSWORD" ]; then
        sudo sed -i "s/^#\?USERNAME=.*/USERNAME=\"$SPOTIFY_USERNAME\"/" "$RASPOTIFY_CONF"
        sudo sed -i "s/^#\?PASSWORD=.*/PASSWORD=\"$SPOTIFY_PASSWORD\"/" "$RASPOTIFY_CONF"
        sudo chown root:root "$RASPOTIFY_CONF"
        sudo chmod 600 "$RASPOTIFY_CONF"
        echo "    Raspotify credentials set from .env (owned by root:root, mode 0600)"
    else
        echo "    WARNING: SPOTIFY_USERNAME / SPOTIFY_PASSWORD not found in .env"
        echo "             Add them and re-run, or set manually in $RASPOTIFY_CONF"
    fi
else
    echo "    WARNING: $RASPOTIFY_CONF not found — configure it manually."
fi

# Raspotify ships as a root system service, which can't see the per-user PulseAudio
# default sink that bluetooth_ctrl manipulates. Run it as the same user (and point it
# at that user's PulseAudio socket) so music and voice agree on where audio goes.
RASPOTIFY_OVERRIDE_DIR="/etc/systemd/system/raspotify.service.d"
sudo mkdir -p "$RASPOTIFY_OVERRIDE_DIR"
sudo tee "$RASPOTIFY_OVERRIDE_DIR/override.conf" >/dev/null <<EOF
[Service]
User=$USER
Environment=XDG_RUNTIME_DIR=/run/user/$USER_ID
Environment=PULSE_SERVER=unix:/run/user/$USER_ID/pulse/native
EOF
echo "    Raspotify service overridden to run as '$USER' and use its PulseAudio session."

# Ensure the user's audio session exists at boot before any interactive login, so
# both omega7.service and raspotify.service can reach it as a headless appliance.
sudo loginctl enable-linger "$USER" || true

sudo systemctl daemon-reload
sudo systemctl enable --now raspotify
echo "    Raspotify service enabled and started."
echo "    This Pi will appear as 'Omega-7' in Spotify Connect."
echo "    Music follows the system default sink (Bluetooth speaker if connected,"
echo "    otherwise Omega-7's own speaker). Set Omega-7's USB output as the default"
echo "    sink once with:  pactl set-default-sink <usb-sink-name>   (run 'pactl list short sinks' to find it)"

# ── 7. Verify audio devices ────────────────────────────────────────────────
echo "[7/7] Checking audio devices..."
python3 -c "
import pyaudio
pa = pyaudio.PyAudio()
print('    Input devices (microphones):')
for i in range(pa.get_device_count()):
    d = pa.get_device_info_by_index(i)
    if d['maxInputChannels'] > 0:
        print(f'      [{i}] {d[\"name\"]}')
print('    Output devices (speakers):')
for i in range(pa.get_device_count()):
    d = pa.get_device_info_by_index(i)
    if d['maxOutputChannels'] > 0:
        print(f'      [{i}] {d[\"name\"]}')
pa.terminate()
"

# ── Echo cancellation ──────────────────────────────────────────────────────
# PipeWire's WebRTC echo canceller removes the skull's own voice from the mic, so
# barge-in ("Servitor…" while it is talking) is heard cleanly. It creates
# echo_cancel.source / echo_cancel.sink, which become the defaults the app uses.
echo "[AEC] Installing PipeWire echo cancellation..."
mkdir -p "$HOME/.config/pipewire/pipewire.conf.d"
cp "$HOME/Servoskull/pipewire-echo-cancel.conf" "$HOME/.config/pipewire/pipewire.conf.d/echo-cancel.conf"
systemctl --user restart pipewire pipewire-pulse wireplumber || true
sleep 3
pactl set-default-sink echo_cancel.sink || echo "    (echo_cancel.sink not found — check the USB sound card names in the config)"
pactl set-default-source echo_cancel.source || true
# Volume is set on echo_cancel.sink; keep the sound card itself at unity gain.
pactl set-sink-volume "$(pactl list short sinks | awk '$2 ~ /^alsa_output\./ {print $2; exit}')" 100% || true

# ── SD-card resilience ─────────────────────────────────────────────────────
# Brown-outs corrupt files that are mid-write, and every write wears the card.
# Keep logs across reboots (for crash forensics) but cap them, and let ext4 batch
# metadata writes (commit=60). Data that must survive a power cut is fsync'd by
# the app itself, so the longer commit interval only affects unimportant writes.
echo "[SD] Configuring persistent, size-capped logs and batched filesystem writes..."
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/99-omega7-persistent.conf >/dev/null <<'JOURNALD'
[Journal]
Storage=persistent
SystemMaxUse=64M
SystemMaxFileSize=8M
MaxRetentionSec=2week
MaxLevelStore=info
JOURNALD
sudo systemctl restart systemd-journald
if ! grep -qE '^[^#]+[[:space:]]/[[:space:]]+ext4[[:space:]]+[^[:space:]]*commit=' /etc/fstab; then
    sudo cp /etc/fstab /etc/fstab.bak
    sudo sed -i -E 's#^([^#][^[:space:]]*[[:space:]]+/[[:space:]]+ext4[[:space:]]+)([^[:space:]]+)#\1\2,commit=60#' /etc/fstab
    if sudo findmnt --verify --tab-file /etc/fstab >/dev/null 2>&1; then
        sudo systemctl daemon-reload
        sudo mount -o remount,commit=60 / || true
    else
        echo "    fstab check failed — restoring backup."
        sudo cp /etc/fstab.bak /etc/fstab
    fi
fi

echo ""
echo "=== Setup complete ==="
echo ""
echo "Next steps:"
echo "  1. Copy your .env file into ~/Servoskull/ (never commit it to git)"
echo "  2. Plug in the UGREEN USB sound card and note its index above"
echo "  3. Set MIC_DEVICE_INDEX to the UGREEN input index"
echo "  4. Set AUDIO_OUTPUT_DEVICE to the UGREEN output index"
echo "  5. Add your Spotify credentials to .env:"
echo "       SPOTIFY_CLIENT_ID=..."
echo "       SPOTIFY_CLIENT_SECRET=..."
echo "     Raspotify is already named 'Omega-7' — Omega-7 will play Spotify locally."
echo "  6. Start the service: sudo systemctl start ${SERVICE_NAME%.service}"
echo "     Or run manually:   cd ~/Servoskull && source .venv/bin/activate && python -m core.main"
