#!/usr/bin/env sh
set -eu

ROOT="$(git rev-parse --show-toplevel)"
mkdir -p "$ROOT/.git/hooks"
cp "$ROOT/scripts/pre-commit" "$ROOT/.git/hooks/pre-commit"
chmod +x "$ROOT/scripts/bump_version.py" "$ROOT/scripts/pre-commit" "$ROOT/.git/hooks/pre-commit"
echo "Installed pre-commit hook at $ROOT/.git/hooks/pre-commit"
