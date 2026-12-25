#!/usr/bin/env bash
# Idempotent installer for tmux-ai-status (local tmux hooks, optional indicators, optional AGY plugin).
# Does NOT modify ~/.tmux.conf, allow-passthrough, status-right, or iTerm2 preferences.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"

PROVIDER=""
ENABLE_INDICATORS=0
INSTALL_HOOKS=1
SOCKET_ARG=()

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --provider <name>   Install native AI provider plugin (supported: antigravity)
  --indicators        Enable optional tmux window status indicators (@ai_window_status)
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
    --indicators)
      ENABLE_INDICATORS=1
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

if [ "${INSTALL_HOOKS}" -eq 1 ]; then
  if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
    run_cli hooks install ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    echo "Info: not inside tmux and no --socket given; skipping live tmux hook registration."
  fi
fi

if [ "${ENABLE_INDICATORS}" -eq 1 ]; then
  if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
    run_cli indicators enable ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    echo "Info: not inside tmux and no --socket given; skipping live window indicator enable."
  fi
fi

if [ -n "${PROVIDER}" ]; then
  case "${PROVIDER}" in
    antigravity|agy)
      if ! command -v agy >/dev/null 2>&1; then
        echo "Error: agy CLI not found on PATH." >&2
        exit 1
      fi
      BUNDLE_DIR="${ROOT_DIR}/dist/tmux-ai-status-antigravity"
      python3 "${ROOT_DIR}/scripts/build_provider_bundle.py" --output "${BUNDLE_DIR}"
      agy plugin validate --strict "${BUNDLE_DIR}"
      agy plugin install "${BUNDLE_DIR}"
      ;;
    *)
      echo "Error: unsupported provider '${PROVIDER}'. Supported: antigravity" >&2
      exit 1
      ;;
  esac
fi

run_cli doctor || true
