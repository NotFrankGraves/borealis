#!/bin/bash
# BOREALIS installer
# Supports two install modes:
#   --hat       Pi Zero 2W + Pimoroni Pirate Audio HAT (display + GPIO + DAC)
#   --headless  Any Linux machine, web UI only, no hardware required
#
# Usage:
#   sudo bash INSTALL.sh           (auto-detect, prompts for choices)
#   sudo bash INSTALL.sh --hat
#   sudo bash INSTALL.sh --headless
set -e

BOREALIS_DIR="$(cd "$(dirname "$0")" && pwd)"
BOREALIS_USER="${SUDO_USER:-$(logname 2>/dev/null || echo $USER)}"

echo ""
echo "╔══════════════════════════════════════╗"
echo "║         BOREALIS  Installer          ║"
echo "╚══════════════════════════════════════╝"
echo ""

# ── Detect install mode ────────────────────────────────────────────────────────
MODE=""
if [ "$1" = "--headless" ]; then
    MODE="headless"
elif [ "$1" = "--hat" ]; then
    MODE="hat"
else
    if [ -f /boot/firmware/config.txt ] || [ -f /boot/config.txt ]; then
        echo "Raspberry Pi detected."
        echo ""
        echo "  [1] Full install — Pi Zero 2W + Pimoroni Pirate Audio HAT"
        echo "       (display, GPIO buttons, PCM5100A DAC)"
        echo "  [2] Headless — web UI only, no hardware required"
        echo ""
        read -rp "Choose [1/2]: " choice
        [ "$choice" = "2" ] && MODE="headless" || MODE="hat"
    else
        echo "No Raspberry Pi boot config detected — using headless mode."
        MODE="headless"
    fi
fi

# ── Boot-on-startup prompt ─────────────────────────────────────────────────────
echo ""
read -rp "Enable BOREALIS to start automatically on boot? [y/N]: " boot_choice
ENABLE_BOOT=false
[[ "$boot_choice" =~ ^[Yy]$ ]] && ENABLE_BOOT=true

echo ""
echo "  Mode:       $( [ "$MODE" = "hat" ] && echo "Full (HAT + display)" || echo "Headless (web UI only)" )"
echo "  User:       $BOREALIS_USER"
echo "  Dir:        $BOREALIS_DIR"
echo "  Start boot: $( $ENABLE_BOOT && echo "Yes" || echo "No" )"
echo ""

# ── 1. System packages ────────────────────────────────────────────────────────
echo "[1/5] Installing system packages..."
apt-get update -qq
apt-get install -y \
    python3-venv python3-dev \
    vlc libvlc-dev \
    ffmpeg \
    bluez \
    pipewire pipewire-audio pipewire-pulse \
    wireplumber libspa-0.2-bluetooth \
    fonts-dejavu-core \
    python3-dbus python3-gi gir1.2-glib-2.0 \
    2>/dev/null

apt-get remove -y pulseaudio-module-bluetooth 2>/dev/null || true

# ── 2. HAT config (SPI + DAC overlay) ────────────────────────────────────────
if [ "$MODE" = "hat" ]; then
    echo "[2/5] Configuring SPI and Pirate Audio DAC overlay..."
    CONFIG=""
    [ -f /boot/firmware/config.txt ] && CONFIG="/boot/firmware/config.txt"
    [ -f /boot/config.txt ]          && CONFIG="/boot/config.txt"

    if [ -n "$CONFIG" ]; then
        grep -q "dtoverlay=hifiberry-dac" "$CONFIG" \
            || echo "dtoverlay=hifiberry-dac" >> "$CONFIG"
        grep -q "dtparam=spi=on" "$CONFIG" \
            || echo "dtparam=spi=on"          >> "$CONFIG"
        grep -q "gpio=25=op,dh" "$CONFIG" \
            || echo "gpio=25=op,dh"           >> "$CONFIG"
        echo "    Written to $CONFIG"
        echo "    NOTE: reboot required for overlays to take effect"
    else
        echo "    WARNING: could not find config.txt — add these lines manually:"
        echo "      dtoverlay=hifiberry-dac"
        echo "      dtparam=spi=on"
        echo "      gpio=25=op,dh"
    fi
else
    echo "[2/5] Skipping HAT config (headless mode)"
fi

# ── 3. Bluetooth ──────────────────────────────────────────────────────────────
echo "[3/5] Enabling Bluetooth..."
systemctl enable bluetooth 2>/dev/null || true
systemctl start  bluetooth 2>/dev/null || true
usermod -a -G bluetooth "$BOREALIS_USER" 2>/dev/null || true

# ── 4. Python virtualenv + packages ──────────────────────────────────────────
echo "[4/5] Creating Python virtualenv..."
cd "$BOREALIS_DIR"
python3 -m venv venv
venv/bin/pip install --upgrade pip -q

if [ "$MODE" = "hat" ]; then
    venv/bin/pip install -r requirements.txt -q
else
    # Headless — skip st7789 and gpiod (Pi hardware drivers)
    venv/bin/pip install \
        flask yt-dlp python-vlc Pillow feedparser \
        psutil tinytag pexpect -q
fi
echo "    Done"

# ── 5. Directories + systemd service ──────────────────────────────────────────
echo "[5/5] Setting up directories and service..."

HOME_DIR=$(getent passwd "$BOREALIS_USER" 2>/dev/null | cut -d: -f6)
[ -z "$HOME_DIR" ] && HOME_DIR="/home/$BOREALIS_USER"
mkdir -p "$HOME_DIR/music" "$HOME_DIR/Videos"
chown "$BOREALIS_USER:$BOREALIS_USER" "$HOME_DIR/music" "$HOME_DIR/Videos" 2>/dev/null || true

EXEC_FLAGS=""
[ "$MODE" = "headless" ] && EXEC_FLAGS=" --headless"

SERVICE_FILE="/etc/systemd/system/borealis.service"
cat > "$SERVICE_FILE" << SVCEOF
[Unit]
Description=BOREALIS Streaming Audio
After=network.target bluetooth.target sound.target

[Service]
User=root
WorkingDirectory=$BOREALIS_DIR
ExecStart=$BOREALIS_DIR/venv/bin/python main.py$EXEC_FLAGS
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
SVCEOF

systemctl daemon-reload

if $ENABLE_BOOT; then
    systemctl enable borealis
    systemctl start  borealis
    echo "    Service enabled and started"
else
    echo "    Service installed but not enabled"
    echo "    To enable later: sudo systemctl enable borealis"
fi

# ── Done ──────────────────────────────────────────────────────────────────────
IP=$(hostname -I 2>/dev/null | awk '{print $1}')

echo ""
echo "╔══════════════════════════════════════╗"
echo "║           Install complete!          ║"
echo "╚══════════════════════════════════════╝"
echo ""

if [ "$MODE" = "hat" ]; then
    echo "  Reboot required (SPI + DAC overlay):"
    echo "    sudo reboot"
    echo ""
    echo "  After reboot, start manually:"
    echo "    sudo $BOREALIS_DIR/venv/bin/python $BOREALIS_DIR/main.py"
else
    echo "  Start now:"
    echo "    sudo $BOREALIS_DIR/venv/bin/python $BOREALIS_DIR/main.py --headless"
fi

echo ""
if ! $ENABLE_BOOT; then
    echo "  Start on boot:"
    echo "    sudo systemctl enable borealis"
    echo "    sudo systemctl start borealis"
    echo ""
fi

echo "  Check logs:"
echo "    journalctl -u borealis -f"
echo ""
[ -n "$IP" ] && echo "  Web UI: http://$IP:7777" || echo "  Web UI: http://localhost:7777"
echo ""
