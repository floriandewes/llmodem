#!/usr/bin/env bash
# Start llmodem (TUI + proxy). Config lives in ~/quantenland.ai/llmodem/config.json
set -e
cd "$(dirname "$0")"
exec .venv/bin/python -m llmodem
