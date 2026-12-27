#!/usr/bin/env bash
# Precise, idempotent uninstaller for tmux-ai-status managed tmux hooks and indicators.
# Preserves user hooks ([0]), status-right, tmux-resurrect/continuum, and ~/.tmux.conf.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"
BIN_DIR="${TMUX_AI_STATUS_BIN_DIR:-${HOME}/.local/bin}"
CLI_LINK="${BIN_DIR}/tmux-ai-status"
MANAGED_MARKER="# Managed by tmux-ai-status"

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

if [ ${#SOCKET_ARG[@]} -eq 0 ]; then
  if [ -n "${TMUX_AI_STATUS_SOCKET:-}" ]; then
    SOCKET_ARG=(--socket "${TMUX_AI_STATUS_SOCKET}")
  elif [ -z "${TMUX:-}" ] && command -v tmux >/dev/null 2>&1; then
    DETECTED_SOCKET="$(tmux display-message -p '#{socket_path}' 2>/dev/null || true)"
    if [ -n "${DETECTED_SOCKET}" ]; then
      SOCKET_ARG=(--socket "${DETECTED_SOCKET}")
    fi
  fi
fi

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
  echo "Info: no running tmux server detected (not inside tmux and no --socket given); nothing to remove from a live server."
fi

if [ -f "${CLI_LINK}" ] && grep -qF "${MANAGED_MARKER}" "${CLI_LINK}" 2>/dev/null; then
  rm -f "${CLI_LINK}"
  echo "Removed managed CLI wrapper: ${CLI_LINK}"
fi
