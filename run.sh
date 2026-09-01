#!/usr/bin/env bash
# Start llmodem (TUI + proxy). Config is written next to this checkout
# (config.json in the repo root, gitignored); override with $LLMODEM_DIR.
set -e
cd "$(dirname "$0")"
exec .venv/bin/python -m llmodem
