#!/usr/bin/env bash
# Idempotent installer for tmux-ai-status (local tmux hooks, optional indicators, optional AGY plugin).
# Does NOT modify ~/.tmux.conf, allow-passthrough, status-right, or iTerm2 preferences.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"

PROVIDER=""
DISPLAY_ARGS=()
INSTALL_HOOKS=1
SOCKET_ARG=()

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --provider <name>   Install native AI provider (supported: antigravity, codex, claude, all)
  --indicators        Enable optional tmux window status indicators (@ai_window_status)
  --session-title     Add aggregate status to terminal titles
  --pane-titles       Show provider and status in pane borders
  --no-hooks          Skip installing managed tmux lifecycle hooks (index 98)
  --socket <path>     Target explicit tmux server socket path
  -h, --help          Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --provider)
      PROVIDER="${2:-}"
      shift 2
      ;;
    --indicators|--session-title|--pane-titles)
      DISPLAY_ARGS+=("$1")
      shift
      ;;
    --no-hooks)
      INSTALL_HOOKS=0
      shift
      ;;
    --socket)
      SOCKET_ARG=(--socket "${2:-}")
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (3.8+) is required." >&2
  exit 1
fi

python3 -c 'import sys; assert sys.version_info >= (3, 8)' || {
  echo "Error: Python 3.8+ is required." >&2
  exit 1
}

run_cli() {
  PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m tmux_ai_status.cli "$@"
}

if [ "${INSTALL_HOOKS}" -eq 1 ] && { [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; }; then
  run_cli hooks install ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
fi

if [ ${#DISPLAY_ARGS[@]} -gt 0 ]; then
  if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
    run_cli install --no-hooks "${DISPLAY_ARGS[@]}" ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    echo "Info: not inside tmux and no --socket given; skipping live display setup."
  fi
fi

if [ -n "${PROVIDER}" ]; then
  run_cli install --provider "${PROVIDER}" --no-hooks
fi

run_cli doctor || true
