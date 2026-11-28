#!/usr/bin/env bash
# Thin wrapper delegating Google Drive backup to Cairn's unified `BackupService` (`cairn backup run`).
# Preserves all legacy flags (`--dry-run`, `--mirror`, `--data-only`, `--remote`).

set -euo pipefail

CAIRN_BIN="$(command -v cairn || echo "$HOME/.local/bin/cairn")"
if [[ ! -x "$CAIRN_BIN" ]]; then
  echo "Error: cairn CLI not found. Install via: uv tool install --editable . --python 3.12" >&2
  exit 1
fi

exec "$CAIRN_BIN" backup run "$@"
