#!/usr/bin/env bash
# Cairn local database & artifacts -> Google Drive incremental backup script
# Safe to run while cairn sync / cairn web / sync_tushare_archive.py are running:
#   - Uses SQLite online .backup + PRAGMA quick_check for WAL-safe consistent snapshots
#   - Never uploads .env, secrets, lock files, PID files, or live -wal/-shm files
#   - Uses single-instance atomic lock so scheduled runs never overlap

set -euo pipefail

CAIRN_HOME="${CAIRN_HOME:-$HOME/.cairn}"
DATA_DIR="${CAIRN_DATA_DIR:-$CAIRN_HOME/data}"
REMOTE_BASE="${CAIRN_GDRIVE_REMOTE:-gdrive:cairn-backup}"

DRY_RUN=0
MIRROR_MODE=0
INCLUDE_CONFIG=1
INCLUDE_REPORTS=1

usage() {
  cat <<'EOF'
Usage: sync_gdrive.sh [options]

Options:
  --dry-run        Preview changes without uploading anything to Google Drive
  --mirror         Use `rclone sync` (deletes remote files missing locally) instead of `rclone copy`
  --data-only      Only sync ~/.cairn/data (skip config/ and reports/)
  --remote <SPEC>  Override remote destination (default: gdrive:cairn-backup)
  -h, --help       Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --mirror) MIRROR_MODE=1; shift ;;
    --data-only) INCLUDE_CONFIG=0; INCLUDE_REPORTS=0; shift ;;
    --remote)
      REMOTE_BASE="${2:?Missing value for --remote}"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

command -v rclone >/dev/null 2>&1 || { echo "Error: rclone not found in PATH" >&2; exit 1; }
command -v sqlite3 >/dev/null 2>&1 || { echo "Error: sqlite3 not found in PATH" >&2; exit 1; }

LOCK_DIR="$DATA_DIR/.gdrive-sync.lock"
STAGING_DIR=""

cleanup() {
  if [[ -n "$STAGING_DIR" && -d "$STAGING_DIR" ]]; then
    rm -rf "$STAGING_DIR"
  fi
  if [[ -d "$LOCK_DIR" && -f "$LOCK_DIR/pid" ]]; then
    if [[ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" == "$$" ]]; then
      rm -rf "$LOCK_DIR"
    fi
  fi
}
trap cleanup EXIT INT TERM

# Single-instance lock (with stale PID recovery)
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  OLD_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "Another sync_gdrive.sh instance is already running (PID $OLD_PID). Exiting." >&2
    exit 0
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR"
fi
echo "$$" > "$LOCK_DIR/pid"

RCLONE_ACTION="copy"
if [[ "$MIRROR_MODE" -eq 1 ]]; then
  RCLONE_ACTION="sync"
fi

RCLONE_BASE=(
  --transfers 4
  --checkers 8
  --tpslimit 8
  --tpslimit-burst 8
  --fast-list
  --retries 5
  --low-level-retries 10
  --stats 15s
  --stats-one-line
)

RCLONE_FILTERS=(
  --exclude "*.tmp"
  --exclude "*.part"
  --exclude "*.bak"
  --exclude ".DS_Store"
  --exclude ".env*"
  --exclude "*secret*"
  --exclude "*token*"
  --exclude "*.key"
)

if [[ "$DRY_RUN" -eq 1 ]]; then
  RCLONE_BASE+=(--dry-run)
  echo "[DRY-RUN] No files will be uploaded or modified on $REMOTE_BASE"
fi

echo "==> [$(date '+%Y-%m-%d %H:%M:%S')] Starting Cairn backup to $REMOTE_BASE (mode=$RCLONE_ACTION)"

# 1. SQLite WAL-safe hot backup snapshot
SQLITE_SRC="$DATA_DIR/cairn_state.sqlite"
if [[ -f "$SQLITE_SRC" ]]; then
  STAGING_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cairn-gdrive-snap.XXXXXX")"
  SNAP_FILE="$STAGING_DIR/cairn_state.sqlite"
  echo "==> Creating consistent SQLite snapshot..."
  sqlite3 "$SQLITE_SRC" ".timeout 15000" ".backup '$SNAP_FILE'"
  CHECK_RESULT="$(sqlite3 "$SNAP_FILE" "PRAGMA quick_check;")"
  if [[ "$CHECK_RESULT" != "ok" ]]; then
    echo "Error: SQLite snapshot integrity check failed: $CHECK_RESULT" >&2
    exit 1
  fi
  SNAP_SIZE="$(du -h "$SNAP_FILE" | awk '{print $1}')"
  echo "    Snapshot verified OK ($SNAP_SIZE), uploading to $REMOTE_BASE/data/cairn_state.sqlite ..."
  rclone copyto "$SNAP_FILE" "$REMOTE_BASE/data/cairn_state.sqlite" "${RCLONE_BASE[@]}"
else
  echo "==> Skipping SQLite snapshot ($SQLITE_SRC not found)"
fi

# 2. Parquet market cache (immutable historical partitions)
if [[ -d "$DATA_DIR/cache" ]]; then
  echo "==> Syncing Parquet market cache ($DATA_DIR/cache)..."
  rclone "$RCLONE_ACTION" "$DATA_DIR/cache" "$REMOTE_BASE/data/cache" "${RCLONE_BASE[@]}" "${RCLONE_FILTERS[@]}"
fi

# 3. Tushare / Macro Parquet archive
if [[ -d "$DATA_DIR/macro" ]]; then
  echo "==> Syncing macro Parquet archive ($DATA_DIR/macro)..."
  rclone "$RCLONE_ACTION" "$DATA_DIR/macro" "$REMOTE_BASE/data/macro" "${RCLONE_BASE[@]}" "${RCLONE_FILTERS[@]}"
fi

# 4. Non-secret config YAML (never includes ~/.cairn/.env)
if [[ "$INCLUDE_CONFIG" -eq 1 && -d "$CAIRN_HOME/config" ]]; then
  echo "==> Syncing non-secret configs ($CAIRN_HOME/config)..."
  rclone "$RCLONE_ACTION" "$CAIRN_HOME/config" "$REMOTE_BASE/config" "${RCLONE_BASE[@]}" "${RCLONE_FILTERS[@]}"
fi

# 5. Backtest HTML reports
if [[ "$INCLUDE_REPORTS" -eq 1 && -d "$CAIRN_HOME/reports" ]]; then
  echo "==> Syncing reports ($CAIRN_HOME/reports)..."
  rclone "$RCLONE_ACTION" "$CAIRN_HOME/reports" "$REMOTE_BASE/reports" "${RCLONE_BASE[@]}" "${RCLONE_FILTERS[@]}"
fi

echo "==> [$(date '+%Y-%m-%d %H:%M:%S')] Cairn Google Drive backup completed successfully."
