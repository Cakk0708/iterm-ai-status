#!/usr/bin/env bash
# Precise, idempotent uninstaller for tmux-ai-status managed tmux hooks and indicators.
# Preserves user hooks ([0]), status-right, tmux-resurrect/continuum, and ~/.tmux.conf.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"

CLEAR_STATE=0
PROVIDER=""
SOCKET_ARG=()

usage() {
  cat <<'EOF'
Usage: scripts/uninstall.sh [options]

Options:
  --provider <name>   Also uninstall provider hooks/plugin (antigravity, codex, claude, all)
  --clear-state       Also clear stored @ai_status_record/@ai_status pane options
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
    --clear-state)
      CLEAR_STATE=1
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

run_cli() {
  PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m tmux_ai_status.cli "$@"
}

if [ -n "${PROVIDER}" ]; then
  run_cli uninstall --provider "${PROVIDER}" --no-hooks
fi

if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
  if [ "${CLEAR_STATE}" -eq 1 ]; then
    run_cli uninstall --clear-state ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    run_cli uninstall ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  fi
else
  echo "Info: not inside tmux and no --socket given; nothing to remove from a live server."
fi
