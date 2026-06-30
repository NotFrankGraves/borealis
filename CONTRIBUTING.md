# Contributing to BOREALIS

Thanks for your interest. BOREALIS is a one-file project — the entire application lives in `main.py`. That makes contributions straightforward but also means changes need care.

## Before opening a PR

**Open an issue first** for anything beyond a typo fix. It lets us agree on the approach before you spend time writing code. This is especially important for:
- New features (the scope is intentionally narrow — Pi Zero 2W + Pirate Audio HAT)
- Changes to the web UI layout
- New dependencies (the Pi Zero 2W has limited RAM; every new package matters)

## Hardware target

The primary target is **Raspberry Pi Zero 2W** with the Pimoroni Pirate Audio Headphone HAT. Code that works on a Pi 4 but breaks on the Zero 2W (out of memory, no SPI, wrong GPIO pins) will not be merged.

If you don't have the hardware, note that in your PR — we can test it.

## How to set up

```bash
git clone https://github.com/NotFrankGraves/borealis
cd borealis
python3 -m venv venv
venv/bin/pip install -r requirements.txt
# Run without hardware (no display, no GPIO):
sudo venv/bin/python main.py --headless
```

## Code style

- Single-file architecture: everything stays in `main.py`
- Python 3.9+ — no walrus operator, no match/case
- Keep it readable over clever — the Pi community includes beginners
- Flask routes: keep them thin, logic in named functions
- No new top-level dependencies without discussion

## Submitting

1. Fork and create a branch: `git checkout -b fix/describe-the-fix`
2. Make your change, verify `python -m py_compile main.py` passes
3. Test on hardware if possible, note your Pi model and OS in the PR
4. Open a PR with a clear description of what changed and why

## What we're not looking for

- Node.js, React, or any front-end build step — the web UI is self-contained HTML/CSS/JS in the Python file
- Cloud integrations, accounts, or anything that requires signing up for a service
- Features that require hardware the HAT doesn't have
