#!/usr/bin/env bash
# Start a command as one Claude account: point CLAUDE_CONFIG_DIR at that account's folder and drop
# the variables a parent Claude Code session leaves behind (otherwise the child acts as its sub-session).
# Usage: launch.sh [--dry-run] [--config-dir <資料夾>] -- <指令> [參數...]
#   no --config-dir: the default account (CLAUDE_CONFIG_DIR removed)
set -euo pipefail

child_vars=(CLAUDECODE CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_SESSION_ID CLAUDE_CODE_MESSAGING_SOCKET CLAUDE_CODE_MESSAGING_TOKEN)
dry_run=0
config_dir=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1; shift ;;
    --config-dir) config_dir="${2:?--config-dir 後面要接資料夾}"; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done
config_dir="${config_dir/#\~/$HOME}"  # a quoted ~ is not expanded by the caller
if [ $# -eq 0 ]; then
  echo "用法：launch.sh [--dry-run] [--config-dir 資料夾] -- 指令 [參數...]" >&2
  exit 2
fi

if [ "$dry_run" = 1 ]; then
  echo "清除變數：${child_vars[*]}"
  if [ -n "$config_dir" ]; then
    echo "設定變數：CLAUDE_CONFIG_DIR=$config_dir"
  else
    echo "清除變數：CLAUDE_CONFIG_DIR（預設帳號）"
  fi
  echo "執行：$*"
  exit 0
fi

unset "${child_vars[@]}"
if [ -n "$config_dir" ]; then
  export CLAUDE_CONFIG_DIR="$config_dir"
else
  unset CLAUDE_CONFIG_DIR
fi
exec "$@"
