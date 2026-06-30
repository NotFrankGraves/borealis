# Changelog

## [1.1.0] — 2026-06-29

### Added
- **Sidebar navigation** — fixed left sidebar on desktop, scrollable bottom tab bar on mobile with all 13 tabs
- **Persistent footer player bar** — art thumbnail, title, prev/play/next, progress strip always visible
- **Art-first Now Playing** — full-width album art hero, blurred backdrop, animated visualizer overlay
- **Audio / EQ tab** — 10-band graphic equalizer with presets and preamp, starts disabled
- **Playback speed** — 0.5× to 2.0× (podcasts and local files)
- **Output mode** — Stereo / Mono toggle (useful for single-speaker Pi setups)
- **Sleep timer** — Off / 15 min / 30 min / 1 h / 2 h, stops playback automatically
- **Station import / export** — JSON and M3U format, append or replace
- **Play Next** — insert any queue item to play immediately after current track
- **Queue M3U export** — download current queue as a playlist file
- **Share** — copy web UI address or current stream URL to clipboard
- **Startup station** — auto-play a chosen station on boot (Settings → Startup Station)
- **Stream error state** — "Stream unavailable — tap to retry" banner on player card
- **Volume ± buttons** — step buttons on either side of the volume slider
- **Seek row** — ±10s / ±30s buttons, hidden automatically on live streams
- **Update packages button** — upgrades all pip packages in one tap (Settings → System)
- **CLI flags** — `--port`, `--host`, `--headless` (run without display/GPIO)
- **Headless mode** — web UI only, no ST7789 or GPIO required
- **SIGTERM handler** — saves resume position, releases GPIO on clean shutdown
- **User home detection** — resolves correct `~/music` and `~/Videos` under sudo for any Linux username (`pi`, `dietpi`, `ubuntu`, etc.)
- **Live stream seek protection** — seek API and UI controls blocked for live streams
- **Startup station** — dropdown picker in Settings, auto-plays 3 s after boot

### Removed
- **News RSS tab** — removed entirely from web UI, Python engine, and API
- **Audio Delay (A/V Sync)** — not applicable to audio-only playback
- **Left Only / Right Only / Reverse stereo modes** — niche debugging options removed

### Fixed
- `body max-width: 520px` removed — desktop now shows full sidebar layout
- `getElementById('hm')` JS error that silently killed `refresh()` on every poll, breaking thumbnail and metadata display for YouTube streams
- `populateFeeds()` call in startup that crashed after news removal
- `seek-row` visibility — now correctly hidden for live radio streams
- Duplicate Station Import / Export card in Settings
- Mobile bottom tab bar now includes all 13 tabs (was missing Podcasts, History, Bookmarks, Audio, Bluetooth, System, Settings)
- Hardcoded `/home/dietpi` paths replaced with runtime user resolution

## [1.0.0] — 2026-06-28

Initial release.

- VLC-backed playback: radio streams, YouTube/URL via yt-dlp, podcasts, local library
- Pimoroni Pirate Audio HAT support: ST7789 240×240 display, 4 GPIO buttons
- Web UI: radio station list, YouTube search, queue, history, bookmarks, playlists
- SQLite history and resume position
- Bluetooth audio output via bluetoothctl / pexpect
- yt-dlp download engine with format presets
- File upload, A-B loop, stream recording, ReplayGain, crossfade
- Flask web server on port 7777
