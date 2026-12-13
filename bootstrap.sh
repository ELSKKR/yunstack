#!/usr/bin/env bash
# yunstack macOS / Linux one-click bootstrap.
#
# Installs yunstack project config into a target project directory
# (`.yunstack/workflow.yaml`, `.claude/settings.json` hooks pointing to `<yunstack>`)
# without touching `~/.claude/` or other existing projects.
# Pass `--install-tools` to also install missing external tools (git, herdr, gh, claude, agy).
#
# Usage:
#   ./bootstrap.sh [--project <dir>] [--preset <name>] [--install-tools] [--os macos|linux]

set -euo pipefail

# Bash builtins only, no `dirname`: the script must run even when PATH is minimal; strips after the last / or \.
SCRIPT_PATH="${BASH_SOURCE[0]}"
case "$SCRIPT_PATH" in
  */*|*\\*) SCRIPT_DIR="${SCRIPT_PATH%[/\\]*}" ;;
  *) SCRIPT_DIR="." ;;
esac
YUNSTACK_DIR="$(cd "$SCRIPT_DIR" && pwd)"

PROJECT="."
PRESET="personal-app"
INSTALL_TOOLS=0
TARGET_OS=""

usage() {
  cat <<'EOF'
Usage: ./bootstrap.sh [project_dir] [--project <dir>] [--preset <name>] [--install-tools] [--os macos|linux]
  --project <dir>   目標專案資料夾（預設目前資料夾）
  --preset <name>   初始 preset（預設 personal-app）
  --install-tools   全裝模式：自動安裝缺少的外部工具（git、herdr、gh、claude、agy）
  --os <os>         指定目標系統（macos 或 linux；預設自動偵測）
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --project)
      if [[ $# -lt 2 ]]; then
        echo "[FAIL] --project 缺少資料夾路徑" >&2
        exit 2
      fi
      PROJECT="$2"
      shift 2
      ;;
    --preset)
      if [[ $# -lt 2 ]]; then
        echo "[FAIL] --preset 缺少名稱" >&2
        exit 2
      fi
      PRESET="$2"
      shift 2
      ;;
    --install-tools)
      INSTALL_TOOLS=1
      shift
      ;;
    --os)
      if [[ $# -lt 2 ]]; then
        echo "[FAIL] --os 缺少系統名稱（macos 或 linux）" >&2
        exit 2
      fi
      TARGET_OS="$2"
      shift 2
      ;;
    -*)
      echo "[FAIL] 不認識的參數：$1" >&2
      usage >&2
      exit 2
      ;;
    *)
      PROJECT="$1"
      shift
      ;;
  esac
done

if [[ -z "$TARGET_OS" ]]; then
  case "$(uname -s)" in
    Darwin*) TARGET_OS="macos" ;;
    *)       TARGET_OS="linux" ;;
  esac
fi

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  echo "[FAIL] 找不到 Python 3.10+。" >&2
  if [[ "$TARGET_OS" == "macos" ]]; then
    echo "請先安裝 Python：brew install python" >&2
  else
    echo "請先安裝 Python：sudo apt-get update && sudo apt-get install -y python3" >&2
  fi
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "[FAIL] Python 版本過舊，需要 Python 3.10 以上。" >&2
  exit 1
fi

ARGS=("$YUNSTACK_DIR/tools/bootstrap.py" "--project" "$PROJECT" "--preset" "$PRESET" "--os" "$TARGET_OS")
if [[ "$INSTALL_TOOLS" -eq 1 ]]; then
  ARGS+=("--install-tools")
fi

exec "$PYTHON_BIN" "${ARGS[@]}"
