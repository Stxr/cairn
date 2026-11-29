#!/usr/bin/env bash
# Cairn unified persistent background job manager (macOS launchd + caffeinate).
#
# Centralizes ALL inbound (remote -> local) and outbound (local -> remote)
# data-sync and backup pipelines under a single CLI so long-running tasks never
# die when a terminal closes or an AI agent restarts:
#
#   Inbound  (remote -> local):
#     - longbridge (lb, sync380) : Longbridge 380-symbol 1m incremental cache sync
#     - tushare    (ts)          : Tushare Phase 1-6 macro/daily/adj/1m archive sync
#     - catalog    (cat)         : CN/HK/US security name directory sync (zero quota)
#
#   Outbound (local -> remote):
#     - gdrive     (gd)          : SQLite WAL hot-backup + Parquet -> Google Drive
#
# Usage:
#   jobs.sh status  [longbridge|tushare|gdrive|catalog|all]
#   jobs.sh start   <job> [--daily HH:MM | --every SEC] [-- <extra-args...>]
#   jobs.sh stop    <job|all>
#   jobs.sh restart <job> [--daily HH:MM | --every SEC] [-- <extra-args...>]
#   jobs.sh logs    <job> [-f] [-n LINES]

set -euo pipefail

CAIRN_HOME="${CAIRN_HOME:-$HOME/.cairn}"
DATA_DIR="${CAIRN_DATA_DIR:-$CAIRN_HOME/data}"
LOGS_DIR="${CAIRN_LOGS_DIR:-$CAIRN_HOME/logs}"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
GUI_DOMAIN="gui/$(id -u)"

SCRIPT_SOURCE="${BASH_SOURCE[0]}"
while [[ -L "$SCRIPT_SOURCE" ]]; do
  SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_SOURCE")" && pwd)"
  SCRIPT_SOURCE="$(readlink "$SCRIPT_SOURCE")"
  [[ "$SCRIPT_SOURCE" != /* ]] && SCRIPT_SOURCE="$SCRIPT_DIR/$SCRIPT_SOURCE"
done
SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_SOURCE")" && pwd)"
FALLBACK_REPO_ROOT="$(cd -P "$SCRIPT_DIR/.." && pwd)"

ALL_JOBS=(daemon daily-apac daily-us daily-gap-check longbridge tushare gdrive catalog)

usage() {
  cat <<'EOF'
Cairn 统一数据同步与备份任务总控（macOS launchd + caffeinate）

用法:
  jobs.sh status  [job|all]                               查看全部或指定任务状态与进度（默认 all）
  jobs.sh start   <job> [--daily HH:MM | --every SEC] [-- ARGS...]
                                                          托管到 launchd 启动/断点续跑（不重复启动）
  jobs.sh stop    <job|all>                               停止 launchd 任务
  jobs.sh restart <job> [--daily HH:MM | --every SEC] [-- ARGS...]
                                                          停止并重新启动
  jobs.sh logs    <job> [-f] [-n N]                       查看或实时追踪日志

支持的任务（含别名）:
  远端 → 本地（拉取）:
    longbridge (lb, sync380) -> com.cairn.sync380         Longbridge 380 标的 1m 增量拉取
    tushare    (ts)          -> com.cairn.tushare-sync    Tushare Phase 1-6 归档断点续传
    catalog    (cat)         -> com.cairn.catalog-sync    港/美/A 三地证券名称目录（零配额）
  本地 → 远端（备份）:
    gdrive     (gd)          -> com.cairn.gdrive-sync     SQLite WAL 热备 + Parquet 增量上传 Google Drive

常用示例:
  ~/.cairn/scripts/jobs.sh status
  ~/.cairn/scripts/jobs.sh start tushare
  ~/.cairn/scripts/jobs.sh start longbridge
  ~/.cairn/scripts/jobs.sh start gdrive                   # 立即后台上传（防断连/防休眠）
  ~/.cairn/scripts/jobs.sh start gdrive --daily 23:30     # 立即运行一次 + 每天 23:30 定时备份
  ~/.cairn/scripts/jobs.sh start gdrive -- --dry-run      # 透传参数给 sync_gdrive.sh
  ~/.cairn/scripts/jobs.sh logs tushare -f
  ~/.cairn/scripts/jobs.sh logs gdrive -f
  ~/.cairn/scripts/jobs.sh stop tushare
EOF
}

resolve_cairn_bin() {
  if command -v cairn >/dev/null 2>&1; then
    command -v cairn
  elif [[ -x "$HOME/.local/bin/cairn" ]]; then
    echo "$HOME/.local/bin/cairn"
  else
    echo "ERROR: 未找到 cairn 命令，请先运行: uv tool install --editable . --python 3.12" >&2
    exit 1
  fi
}

resolve_cairn_python() {
  local cairn_bin="$1"
  local first_line shebang interp
  first_line="$(head -n 1 "$cairn_bin" 2>/dev/null || true)"
  if [[ "$first_line" == "#!"* ]]; then
    shebang="${first_line#\#!}"
    shebang="${shebang#"${shebang%%[![:space:]]*}"}"
    interp="${shebang%% *}"
    if [[ "$interp" != "/usr/bin/env" && -x "$interp" ]]; then
      echo "$interp"
      return 0
    fi
  fi
  if [[ -x "$HOME/.local/share/uv/tools/cairn/bin/python3" ]]; then
    echo "$HOME/.local/share/uv/tools/cairn/bin/python3"
    return 0
  fi
  command -v python3
}

resolve_repo_root() {
  local py="$1"
  local detected=""
  detected="$("$py" -c "from cairn.core.config import find_repo_root; r = find_repo_root(); print(r if r else '')" 2>/dev/null || true)"
  if [[ -n "$detected" && -d "$detected/scripts" ]]; then
    echo "$detected"
  else
    echo "$FALLBACK_REPO_ROOT"
  fi
}

normalize_job() {
  case "${1:-}" in
    daemon|web) echo "daemon" ;;
    daily-apac|apac) echo "daily-apac" ;;
    daily-us|us) echo "daily-us" ;;
    daily-gap-check|gap-check|gaps) echo "daily-gap-check" ;;
    tushare|ts) echo "tushare" ;;
    longbridge|lb|sync380) echo "longbridge" ;;
    gdrive|gd) echo "gdrive" ;;
    catalog|cat) echo "catalog" ;;
    all) echo "all" ;;
    *)
      echo "ERROR: 未知任务名称 '${1:-}'（支持: daemon | daily-apac | daily-us | longbridge | tushare | gdrive | catalog | all）" >&2
      exit 1
      ;;
  esac
}

# Sets globals: JOB_LABEL JOB_DIR_TAG JOB_PLIST JOB_LOG JOB_PID_FILE JOB_LOCK_PID_FILE
load_job_meta() {
  local job="$1"
  JOB_LOCK_PID_FILE=""
  case "$job" in
    daemon)
      JOB_LABEL="com.cairn.daemon"
      JOB_DIR_TAG="常驻核心"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.daemon.plist"
      JOB_LOG="$LOGS_DIR/cairn-daemon.log"
      JOB_PID_FILE="$DATA_DIR/daemon.pid"
      ;;
    daily-apac)
      JOB_LABEL="com.cairn.daily-sync-apac"
      JOB_DIR_TAG="每日盘后"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.daily-sync-apac.plist"
      JOB_LOG="$LOGS_DIR/daily-sync-apac.log"
      JOB_PID_FILE="$DATA_DIR/daily-sync-apac.pid"
      ;;
    daily-us)
      JOB_LABEL="com.cairn.daily-sync-us"
      JOB_DIR_TAG="每日盘后"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.daily-sync-us.plist"
      JOB_LOG="$LOGS_DIR/daily-sync-us.log"
      JOB_PID_FILE="$DATA_DIR/daily-sync-us.pid"
      ;;
    daily-gap-check)
      JOB_LABEL="com.cairn.daily-gap-check"
      JOB_DIR_TAG="每日补洞"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.daily-gap-check.plist"
      JOB_LOG="$LOGS_DIR/daily-gap-check.log"
      JOB_PID_FILE="$DATA_DIR/daily-gap-check.pid"
      ;;
    tushare)
      JOB_LABEL="com.cairn.tushare-sync"
      JOB_DIR_TAG="远端→本地"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.tushare-sync.plist"
      JOB_LOG="$LOGS_DIR/tushare-sync.log"
      JOB_PID_FILE="$DATA_DIR/tushare-sync.pid"
      ;;
    longbridge)
      JOB_LABEL="com.cairn.sync380"
      JOB_DIR_TAG="远端→本地"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.sync380.plist"
      JOB_LOG="$LOGS_DIR/sync-380-3y-1m.log"
      JOB_PID_FILE="$DATA_DIR/sync-380.pid"
      ;;
    gdrive)
      JOB_LABEL="com.cairn.gdrive-backup"
      JOB_DIR_TAG="本地→远端"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.gdrive-backup.plist"
      JOB_LOG="$LOGS_DIR/gdrive-backup.log"
      JOB_PID_FILE="$DATA_DIR/gdrive-backup.pid"
      JOB_LOCK_PID_FILE="$DATA_DIR/.backup.lock"
      ;;
    catalog)
      JOB_LABEL="com.cairn.catalog-sync"
      JOB_DIR_TAG="远端→本地"
      JOB_PLIST="$LAUNCH_AGENTS_DIR/com.cairn.catalog-sync.plist"
      JOB_LOG="$LOGS_DIR/catalog-sync.log"
      JOB_PID_FILE="$DATA_DIR/catalog-sync.pid"
      ;;
  esac
}

launchd_job_info() {
  local label="$1"
  launchctl list 2>/dev/null | awk -v lbl="$label" '$3 == lbl { print $1 "\t" $2; exit }'
}

running_pid() {
  local label="$1"
  local info pid
  info="$(launchd_job_info "$label")"
  pid="$(printf '%s' "$info" | cut -f1)"
  if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
    echo "$pid"
  fi
}

external_lock_pid() {
  local lock_pid_file="$1"
  if [[ -n "$lock_pid_file" && -f "$lock_pid_file" ]]; then
    local pid
    pid="$(python3 - "$lock_pid_file" <<'PY' 2>/dev/null || true
import json, sys
raw = open(sys.argv[1], encoding="utf-8", errors="ignore").read().strip()
if raw.isdigit():
    print(raw)
else:
    try:
        d = json.loads(raw)
        if isinstance(d, dict) and d.get("pid"):
            print(int(d["pid"]))
    except Exception:
        pass
PY
)"
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
    fi
  fi
}

write_plist() {
  local py="$1"
  local plist_path="$2"
  local label="$3"
  local log_path="$4"
  local daily_hm="$5"
  local every_sec="$6"
  shift 6

  mkdir -p "$(dirname "$plist_path")" "$LOGS_DIR" "$DATA_DIR"
  "$py" - "$plist_path" "$label" "$log_path" "$CAIRN_HOME" "$HOME" "$daily_hm" "$every_sec" "$@" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

plist_path = Path(sys.argv[1])
label = sys.argv[2]
log_path = sys.argv[3]
work_dir = sys.argv[4]
home_dir = sys.argv[5]
daily_hm = sys.argv[6].strip()
every_sec = sys.argv[7].strip()
program_args = sys.argv[8:]

payload = {
    "Label": label,
    "ProgramArguments": program_args,
    "WorkingDirectory": work_dir,
    "StandardOutPath": log_path,
    "StandardErrorPath": log_path,
    "RunAtLoad": True,
    "KeepAlive": False,
    "EnvironmentVariables": {
        "COLUMNS": "140",
        "HOME": home_dir,
        "PATH": f"{home_dir}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "PYTHONUNBUFFERED": "1",
    },
}

if daily_hm:
    parts = daily_hm.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise SystemExit(f"ERROR: --daily 格式必须为 HH:MM，收到: {daily_hm}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise SystemExit(f"ERROR: --daily 时间超出范围: {daily_hm}")
    payload["StartCalendarInterval"] = {"Hour": hour, "Minute": minute}

if every_sec:
    if not every_sec.isdigit() or int(every_sec) < 60:
        raise SystemExit(f"ERROR: --every 必须为 >= 60 的整数秒，收到: {every_sec}")
    payload["StartInterval"] = int(every_sec)

tmp = plist_path.with_suffix(".plist.tmp")
with tmp.open("wb") as fp:
    plistlib.dump(payload, fp, fmt=plistlib.FMT_XML, sort_keys=True)
os.replace(tmp, plist_path)
PY
  plutil -lint "$plist_path" >/dev/null
}

read_plist_schedule() {
  local plist_path="$1"
  [[ -f "$plist_path" ]] || return 0
  python3 - "$plist_path" <<'PY'
import plistlib, sys
try:
    with open(sys.argv[1], "rb") as fp:
        d = plistlib.load(fp)
    parts = []
    cal = d.get("StartCalendarInterval")
    if isinstance(cal, dict) and "Hour" in cal and "Minute" in cal:
        parts.append(f"每天 {int(cal['Hour']):02d}:{int(cal['Minute']):02d}")
    iv = d.get("StartInterval")
    if isinstance(iv, int) and iv > 0:
        parts.append(f"每 {iv}s")
    if parts:
        print(" / ".join(parts))
except Exception:
    pass
PY
}

print_one_status() {
  local job="$1"
  load_job_meta "$job"
  local info pid exit_code etime ext_pid sched
  info="$(launchd_job_info "$JOB_LABEL")"
  pid=""
  exit_code=""
  if [[ -n "$info" ]]; then
    pid="$(printf '%s' "$info" | cut -f1)"
    exit_code="$(printf '%s' "$info" | cut -f2)"
  fi
  ext_pid="$(external_lock_pid "$JOB_LOCK_PID_FILE")"
  sched="$(read_plist_schedule "$JOB_PLIST")"

  echo "=== $job [$JOB_DIR_TAG] ($JOB_LABEL) ==="
  if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
    etime="$(ps -p "$pid" -o etime= 2>/dev/null | xargs || echo "-")"
    echo "  状态:     运行中 (launchd RUNNING) | PID=$pid | 运行时长=$etime"
  elif [[ -n "$ext_pid" ]]; then
    etime="$(ps -p "$ext_pid" -o etime= 2>/dev/null | xargs || echo "-")"
    echo "  状态:     运行中 (外部进程) | PID=$ext_pid | 运行时长=$etime"
  elif [[ -n "$info" ]]; then
    echo "  状态:     空闲/上次已结束 (last_exit=$exit_code)"
  else
    echo "  状态:     未启动 (STOPPED)"
  fi

  if [[ -n "$sched" ]]; then
    echo "  定时计划: $sched"
  fi

  if [[ -f "$JOB_LOG" ]]; then
    local mtime_str mtime_epoch now_epoch age_sec
    mtime_str="$(stat -f '%Sm' -t '%Y-%m-%d %H:%M:%S' "$JOB_LOG" 2>/dev/null || echo "-")"
    mtime_epoch="$(stat -f '%m' "$JOB_LOG" 2>/dev/null || echo "0")"
    now_epoch="$(date +%s)"
    age_sec=$(( now_epoch - mtime_epoch ))
    echo "  日志:     $JOB_LOG (最后更新: $mtime_str, ${age_sec}s 前)"
  else
    echo "  日志:     $JOB_LOG (尚不存在)"
  fi

  case "$job" in
    tushare)
      local state_file="$DATA_DIR/macro/tushare_sync_state.json"
      if [[ -f "$state_file" ]]; then
        python3 - "$state_file" <<'PY'
import json, sys
from datetime import datetime

d = json.load(open(sys.argv[1], encoding="utf-8"))
keys = d.get("completed_keys") or []
stats = d.get("stats") or {}
failed = d.get("failed_keys") or {}
upd = d.get("updated_at") or ""
try:
    dt = datetime.fromisoformat(upd).astimezone()
    age = int((datetime.now().astimezone() - dt).total_seconds())
    upd_str = f"{dt.strftime('%Y-%m-%d %H:%M:%S')} ({age}s 前)"
except Exception:
    upd_str = upd or "-"

p1 = sum(k.startswith("p1:") for k in keys)
p2 = sum(k.startswith("p2:") for k in keys)
p3d = sum(k.startswith("p3:cn_day:") for k in keys)
p3a = sum(k.startswith("p3:cn_adj:") for k in keys)
p4 = sum(k.startswith("p4:") for k in keys)
p5 = sum(k.startswith("p5:") for k in keys)
p6 = sum(k.startswith("p6:1m_done:") for k in keys)
print(f"  阶段:     {d.get('current_phase', '-')} | 检查点更新: {upd_str}")
print(f"  进度:     P1={p1} | P2={p2} | P3(日线={p3d}, 复权={p3a}) | P4={p4} | P5={p5} | P6={p6}")
print(f"  统计:     累计保存 {stats.get('bars_saved', 0):,} bars | 限频退避 {stats.get('rate_limit_hits', 0)} 次 | 失败键 {len(failed)}")
PY
      fi
      ;;
    longbridge)
      if [[ -f "$JOB_LOG" ]]; then
        local last_line
        last_line="$(grep -E '^\[[0-9]+/[0-9]+\]' "$JOB_LOG" | tail -n 1 || true)"
        [[ -n "$last_line" ]] && echo "  最新进度: $last_line"
      fi
      ;;
    gdrive|catalog)
      if [[ -f "$JOB_LOG" ]]; then
        local last_line
        last_line="$(grep -v '^[[:space:]]*$' "$JOB_LOG" | tail -n 1 || true)"
        [[ -n "$last_line" ]] && echo "  最新日志: $last_line"
      fi
      ;;
  esac
}

cmd_start() {
  local job
  job="$(normalize_job "${1:-}")"
  if [[ "$job" == "all" ]]; then
    echo "ERROR: start 请指定具体任务（longbridge / tushare / gdrive / catalog），避免同时误启全部任务。" >&2
    exit 1
  fi
  shift || true

  local daily_hm=""
  local every_sec=""
  local extra_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --daily)
        daily_hm="${2:?Missing value for --daily (format HH:MM)}"
        shift 2
        ;;
      --every)
        every_sec="${2:?Missing value for --every (seconds)}"
        shift 2
        ;;
      --)
        shift
        extra_args=("$@")
        break
        ;;
      *)
        extra_args+=("$1")
        shift
        ;;
    esac
  done

  load_job_meta "$job"

  local existing_pid ext_pid
  existing_pid="$(running_pid "$JOB_LABEL")"
  ext_pid="$(external_lock_pid "$JOB_LOCK_PID_FILE")"
  if [[ -n "$existing_pid" ]]; then
    echo "ℹ 任务 $job ($JOB_LABEL) 已在 launchd 中运行 (PID=$existing_pid)，跳过重复启动。"
    echo "  如需重启请运行: $0 restart $job"
    print_one_status "$job"
    return 0
  fi
  if [[ -n "$ext_pid" ]]; then
    echo "ℹ 任务 $job 当前已有外部进程在运行 (PID=$ext_pid)，跳过重复启动。"
    print_one_status "$job"
    return 0
  fi

  local cairn_bin cairn_py repo_root
  cairn_bin="$(resolve_cairn_bin)"
  cairn_py="$(resolve_cairn_python "$cairn_bin")"
  repo_root="$(resolve_repo_root "$cairn_py")"

  local prog_args=()
  case "$job" in
    daemon)
      echo "ℹ 常驻核心服务请使用: cairn daemon install-launchd" >&2
      exit 0
      ;;
    daily-apac)
      [[ ${#extra_args[@]} -eq 0 ]] && extra_args=(--markets CN,HK --max-retries 15 --trigger launchd)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" ops sync-daily "${extra_args[@]}")
      ;;
    daily-us)
      [[ ${#extra_args[@]} -eq 0 ]] && extra_args=(--markets US --max-retries 15 --trigger launchd)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" ops sync-daily "${extra_args[@]}")
      ;;
    daily-gap-check)
      [[ ${#extra_args[@]} -eq 0 ]] && extra_args=(--lookback-days 14 --max-retries 15 --trigger launchd)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" ops repair-gaps "${extra_args[@]}")
      ;;
    tushare)
      [[ ${#extra_args[@]} -eq 0 ]] && extra_args=(--phases 1,2,3,4,5,6 --interval 1.7 --backoff 65)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" sync --source tushare "${extra_args[@]}")
      ;;
    longbridge)
      [[ ${#extra_args[@]} -eq 0 ]] && extra_args=(--period 1m --start 2023-11-01 --session intraday)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" sync --source longbridge "${extra_args[@]}")
      ;;
    gdrive)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" backup run --source launchd "${extra_args[@]}")
      ;;
    catalog)
      prog_args=(/usr/bin/caffeinate -i "$cairn_bin" catalog sync "${extra_args[@]}")
      ;;
  esac

  write_plist "$cairn_py" "$JOB_PLIST" "$JOB_LABEL" "$JOB_LOG" "$daily_hm" "$every_sec" "${prog_args[@]}"

  launchctl bootout "$GUI_DOMAIN/$JOB_LABEL" 2>/dev/null || true
  launchctl bootstrap "$GUI_DOMAIN" "$JOB_PLIST"

  sleep 2
  local new_pid info exit_code
  new_pid="$(running_pid "$JOB_LABEL")"
  if [[ -n "$new_pid" ]]; then
    echo "$new_pid" > "$JOB_PID_FILE"
    echo "✓ 任务 $job 已通过 launchd 启动 (PID=$new_pid, label=$JOB_LABEL)"
  else
    info="$(launchd_job_info "$JOB_LABEL")"
    exit_code="$(printf '%s' "$info" | cut -f2)"
    if [[ "$exit_code" == "0" ]]; then
      echo "✓ 任务 $job 已执行并正常完成 (exit_code=0)"
    else
      echo "✗ 任务 $job ($JOB_LABEL) 启动后异常退出 (exit_code=${exit_code:-unknown})，请检查日志: $JOB_LOG" >&2
      tail -n 20 "$JOB_LOG" 2>/dev/null || true
      exit 1
    fi
  fi

  echo "  命令: ${prog_args[*]}"
  [[ -n "$daily_hm" ]] && echo "  定时: 每天 $daily_hm 自动执行"
  [[ -n "$every_sec" ]] && echo "  定时: 每 ${every_sec}s 自动执行"
  echo "  日志: $JOB_LOG"
  echo "  追踪: $0 logs $job -f"
}

cmd_stop() {
  local job
  job="$(normalize_job "${1:-}")"
  if [[ "$job" == "all" ]]; then
    for j in "${ALL_JOBS[@]}"; do
      cmd_stop "$j"
    done
    return 0
  fi

  load_job_meta "$job"
  local pid
  pid="$(running_pid "$JOB_LABEL")"
  if launchctl bootout "$GUI_DOMAIN/$JOB_LABEL" 2>/dev/null; then
    if [[ -n "$pid" ]]; then
      local waited=0
      while kill -0 "$pid" 2>/dev/null && [[ "$waited" -lt 50 ]]; do
        sleep 0.1
        waited=$(( waited + 1 ))
      done
    fi
    rm -f "$JOB_PID_FILE"
    echo "✓ 已停止任务 $job ($JOB_LABEL${pid:+, PID=$pid})"
  else
    rm -f "$JOB_PID_FILE"
    echo "ℹ 任务 $job ($JOB_LABEL) 当前未加载。"
  fi
}

cmd_logs() {
  local job
  job="$(normalize_job "${1:-}")"
  if [[ "$job" == "all" ]]; then
    echo "ERROR: logs 子命令请指定单个任务: longbridge | tushare | gdrive | catalog" >&2
    exit 1
  fi
  shift || true

  local follow=0
  local lines=50
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--follow) follow=1; shift ;;
      -n|--lines)
        lines="${2:?Missing value for -n/--lines}"
        shift 2
        ;;
      *)
        echo "ERROR: 未知参数 '$1'" >&2
        exit 1
        ;;
    esac
  done

  load_job_meta "$job"
  if [[ ! -f "$JOB_LOG" ]]; then
    echo "日志文件尚不存在: $JOB_LOG"
    exit 1
  fi
  if [[ "$follow" -eq 1 ]]; then
    exec tail -n "$lines" -f "$JOB_LOG"
  else
    tail -n "$lines" "$JOB_LOG"
  fi
}

main() {
  local cmd="${1:-}"
  if [[ -z "$cmd" || "$cmd" == "-h" || "$cmd" == "--help" || "$cmd" == "help" ]]; then
    usage
    exit 0
  fi
  shift

  case "$cmd" in
    status)
      local target
      target="$(normalize_job "${1:-all}")"
      if [[ "$target" == "all" ]]; then
        local first=1
        for j in "${ALL_JOBS[@]}"; do
          [[ "$first" -eq 0 ]] && echo ""
          first=0
          print_one_status "$j"
        done
      else
        print_one_status "$target"
      fi
      ;;
    start)
      cmd_start "$@"
      ;;
    stop)
      cmd_stop "${1:-}"
      ;;
    restart)
      local target="${1:-}"
      if [[ -z "$target" || "$target" == "all" ]]; then
        echo "ERROR: restart 请指定单个任务: longbridge | tushare | gdrive | catalog" >&2
        exit 1
      fi
      cmd_stop "$target"
      cmd_start "$@"
      ;;
    logs)
      cmd_logs "$@"
      ;;
    *)
      echo "ERROR: 未知命令 '$cmd'" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"
