# BOREALIS

A streaming audio OS for Raspberry Pi — built around VLC and yt-dlp.

Runs on a Pi Zero 2W with the Pimoroni Pirate Audio HAT (display, GPIO buttons, PCM5100A DAC),
or headless on any Linux machine with just the web UI.

Named for the aurora borealis visible from the Northwest Territories.

---

## Screenshots

<p align="center">
  <img src="docs/screenshots/borealis-hardware.jpg" width="49%" alt="BOREALIS running on Pirate Audio HAT, showing the YouTube now-playing screen with EQ visualizer">
  <img src="docs/screenshots/borealis-clock-display.jpg" width="49%" alt="BOREALIS clock screen showing the time and date">
</p>

---

## Install

### Option A — Pi Zero 2W + Pimoroni Pirate Audio HAT

Full install with physical display, 4 GPIO buttons, and PCM5100A DAC output.

```bash
git clone https://github.com/NotFrankGraves/borealis
cd borealis
sudo bash INSTALL.sh --hat
sudo reboot
```

After reboot:

```bash
sudo venv/bin/python main.py
```

The installer configures:
- `dtoverlay=hifiberry-dac` — enables the PCM5100A DAC on the HAT
- `dtparam=spi=on` — enables SPI for the ST7789 display
- `gpio=25=op,dh` — display power pin
- BlueZ + PipeWire + PipeWire-Pulse for Bluetooth audio
- A systemd service at `/etc/systemd/system/borealis.service`

---

### Option B — Headless (any Linux machine, web UI only)

No hardware required. Works on Ubuntu, Debian, Arch, Fedora, Raspberry Pi OS,
or any other Linux with Python 3.10+, VLC, and systemd.

```bash
git clone https://github.com/NotFrankGraves/borealis
cd borealis
sudo bash INSTALL.sh --headless
sudo venv/bin/python main.py --headless
```

Or without the installer (manual):

```bash
# System packages
sudo apt install vlc ffmpeg bluez pipewire pipewire-audio pipewire-pulse \
                 wireplumber libspa-0.2-bluetooth python3-venv

# Python packages (no hardware drivers needed)
python3 -m venv venv
venv/bin/pip install flask yt-dlp python-vlc Pillow feedparser psutil tinytag pexpect

# Run
venv/bin/python main.py --headless
```

Web UI is at `http://localhost:7777` or `http://<machine-ip>:7777`

> On headless installs, the physical display and GPIO buttons are simply inactive.
> Every feature is available through the web UI.

---

### Option C — Headless on a Raspberry Pi (no HAT)

Running BOREALIS on a Pi without the Pirate Audio HAT — using the Pi's own
headphone jack, a USB DAC, or HDMI audio instead.

**1. Flash the SD card**

Use [Raspberry Pi Imager](https://www.raspberrypi.com/software/). Choose
Raspberry Pi OS Lite (64-bit recommended). In the imager's settings (gear icon
or `Ctrl+Shift+X`) before writing:
- Set hostname (e.g. `borealis`)
- Enable SSH, set a password or add your public key
- Set Wi-Fi SSID and password if not using Ethernet

This lets you boot the Pi headless and connect immediately over SSH —
no monitor or keyboard needed.

**2. SSH in and update**

```bash
ssh pi@<ip-address>
sudo apt update && sudo apt upgrade -y
```

**3. Clone and install**

```bash
git clone https://github.com/NotFrankGraves/borealis
cd borealis
sudo bash INSTALL.sh --headless
```

When prompted to enable start-on-boot, answer `y` if you want BOREALIS
running automatically every time the Pi powers on — useful if this Pi is
dedicated to BOREALIS. Answer `n` if you'd rather start it manually.

**4. Start it**

```bash
sudo venv/bin/python main.py --headless
```

Or, if you enabled boot-on-startup in step 3, it's already running:

```bash
sudo systemctl status borealis
```

**5. Find the Pi's IP address and open the web UI**

```bash
hostname -I
```

From any device on the same network:

```
http://<pi-ip-address>:7777
```

**Audio output:** the standard Pi headphone jack, a USB DAC, or HDMI all work
out of the box through PipeWire — no `dtoverlay` configuration needed since
there's no HAT DAC to enable. Pick the right output device in
Settings → Audio Output once BOREALIS is running.

---

### Run on boot (all modes)

The installer creates the systemd service automatically. To enable it:

```bash
sudo systemctl enable borealis
sudo systemctl start borealis
```

Check status:

```bash
sudo systemctl status borealis
journalctl -u borealis -f
```

---

## CLI flags

```
--headless        Skip display and GPIO — web UI only
--port 8888       Run on a different port (default: 7777)
--host 0.0.0.0    Bind address (default: 0.0.0.0)
```

---

## Features

### Playback
- **Internet Radio** — preset stations, add/edit/reorder, search/filter
- **Universal Streaming** — paste any YouTube, SoundCloud, Bandcamp, Mixcloud, or 1000+ site URL
- **YouTube Search** — search and stream or download from the web UI
- **Local Library** — scans `~/music` and USB drives, browses by artist/album/track
- **Podcasts** — add RSS feeds, browse episodes, resume from last position

### Queue & Playlists
- **Play Queue** — add from any source, reorder, plays through automatically
- **Named Playlists** — save and reload queues by name
- **Bookmarks** — save a timestamp in any track or stream
- **Shuffle & Repeat** — off / repeat one / repeat all

### Audio
- **Equalizer** — 10-band graphic EQ, preamp, 7 presets
- **Playback speed** — 0.5× to 2.0×
- **Output mode** — Stereo / Mono
- **Crossfade** — configurable fade between queue items
- **ReplayGain** — reads track gain tags and normalises loudness
- **A-B Loop** — set two points and loop a section
- **Sleep timer** — Off / 15 min / 30 min / 1 h / 2 h
- **Stream recording** — capture any stream to MP3 via ffmpeg

### Downloads
- **yt-dlp** — download audio to `~/music` or video to `~/Videos`
- **Format presets** — MP3, FLAC, M4A, Opus, original, playlist, 1080p/720p video

### Bluetooth
- Pair and connect headphones or speakers via BlueZ
- Routes audio through PipeWire on connect
- Works on Pi and standard Linux

### Physical Interface (HAT install only)
- 240×240 ST7789 IPS display via SPI
- 4 GPIO buttons (UP / DOWN / ENTER / BACK) via gpiod v2
- Scrollable now-playing menu: transport, seek, volume, EQ, speed, sleep timer, output
- Screens: Now Playing, Radio, Library, Queue, Podcasts, History, Bluetooth, System, Menu

### Web UI (both modes)
- Sidebar on desktop, scrollable bottom tab bar on mobile (all 13 tabs)
- Persistent player bar with art, title, and transport controls
- Art-first Now Playing layout with animated visualizer
- Dark / light theme, persists across sessions
- Keyboard shortcuts: Space, arrows, M, R, F, [ ], B (see `?`)
- File upload — drag and drop audio files into the library

### Desktop integration (Linux, optional)
- **MPRIS2** — BOREALIS appears as a standard media player on the D-Bus session
  bus. Keyboard media keys (play/pause/next/prev) control it automatically,
  and GNOME/KDE show the current track in their media overlays. Only active
  when run as a regular user with a desktop session (not as a system service).

---

## Hardware (HAT install)

| Component | Part |
|-----------|------|
| Computer | Raspberry Pi Zero 2W |
| HAT | Pimoroni Pirate Audio Headphone HAT |
| Display | ST7789 240×240 IPS |
| DAC | PCM5100A (on HAT) |
| OS | DietPi or Raspberry Pi OS (Debian Trixie/Bookworm) |
| Python | 3.10+ in virtualenv |

---

## Button layout (HAT only)

| Button | BCM pin | Short press | Long press |
|--------|---------|-------------|------------|
| UP | 24 | Scroll up / Volume up | — |
| DOWN | 16 | Scroll down / Volume down | — |
| ENTER | 5 | Confirm / Play | — |
| BACK | 6 | Back | Cycle screens |

---

## Dependencies

### System packages (`apt install`)

| Package | Purpose |
|---------|---------|
| `vlc libvlc-dev` | Audio playback engine |
| `ffmpeg` | Stream recording, format conversion |
| `bluez` | Bluetooth stack |
| `pipewire pipewire-audio pipewire-pulse` | Audio routing |
| `wireplumber libspa-0.2-bluetooth` | PipeWire Bluetooth session manager |

### Python packages (`pip install`)

| Package | Purpose | HAT only |
|---------|---------|----------|
| `flask` | Web server | |
| `python-vlc` | Python VLC bindings | |
| `yt-dlp` | Stream resolution and downloads | |
| `Pillow` | Image processing (art, display) | |
| `feedparser` | Podcast RSS | |
| `psutil` | System stats (CPU, RAM, temp) | |
| `tinytag` | Audio file tag reading | |
| `pexpect` | Bluetooth pairing | |
| `st7789` | ST7789 display driver | ✓ |
| `gpiod` | GPIO button input | ✓ |

---

## File layout

```
borealis/
├── main.py                 Single-file app — playback, display, web server, API
├── radio_stations.json     Station list
├── podcasts.json           Podcast feeds
├── requirements.txt        Python dependencies
├── INSTALL.sh              Installer (--hat or --headless)
├── README.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
└── .github/
    ├── workflows/ci.yml
    └── ISSUE_TEMPLATE/
```

Runtime files (created automatically, not in git):

```
├── settings.json           User settings
├── bookmarks.json          Saved bookmarks
├── playlists.json          Named playlists
├── borealis.db             SQLite — history, library, resume
└── art_cache/              Extracted album art
```

---

## Configuration

All settings save automatically from the web UI (Settings tab) to `settings.json`.

| Setting | Default | Description |
|---------|---------|-------------|
| `volume` | 70 | Startup volume |
| `screensaver_secs` | 120 | Seconds before display dims (HAT) |
| `crossfade_secs` | 0 | Crossfade duration in seconds |
| `replaygain` | false | Apply ReplayGain normalisation |
| `repeat_mode` | `off` | `off` / `one` / `all` |
| `default_sink` | — | Default PipeWire audio output |
| `startup_station` | -1 | Station index to auto-play on boot (-1 = off) |

---

## License

MIT — Corey Alexie, 2026
