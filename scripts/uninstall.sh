#!/usr/bin/env bash
# Precise, idempotent uninstaller for tmux-ai-status managed tmux hooks and indicators.
# Preserves user hooks ([0]), status-right, tmux-resurrect/continuum, and ~/.tmux.conf.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"

CLEAR_STATE=0
SOCKET_ARG=()

usage() {
  cat <<'EOF'
Usage: scripts/uninstall.sh [options]

Options:
  --clear-state       Also clear stored @ai_status_record/@ai_status pane options
  --socket <path>     Target explicit tmux server socket path
  -h, --help          Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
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

if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
  run_cli hooks uninstall ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  run_cli indicators disable ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  if [ "${CLEAR_STATE}" -eq 1 ]; then
    SOCK_VAL=""
    if [ ${#SOCKET_ARG[@]} -ge 2 ]; then
      SOCK_VAL="${SOCKET_ARG[1]}"
    fi
    PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 - "${SOCK_VAL}" <<'PY'
import sys
from tmux_ai_status.core.service import StatusService
from tmux_ai_status.tmux.client import TmuxClient

tmux = TmuxClient(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] else TmuxClient.from_env()[0]
svc = StatusService(tmux)
for rec in svc.list_status():
    svc.clear_pane(rec.pane_id)
print("Cleared stored pane status records.")
PY
  fi
else
  echo "Info: not inside tmux and no --socket given; nothing to remove from a live server."
fi
