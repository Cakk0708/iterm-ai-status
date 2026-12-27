#!/usr/bin/env bash
# Idempotent installer for tmux-ai-status (local tmux hooks, optional indicators, optional AGY plugin).
# Does NOT modify ~/.tmux.conf, allow-passthrough, status-right, or iTerm2 preferences.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"
BIN_DIR="${TMUX_AI_STATUS_BIN_DIR:-${HOME}/.local/bin}"
CLI_LINK="${BIN_DIR}/tmux-ai-status"
MANAGED_MARKER="# Managed by tmux-ai-status"

HAS_ARGS=$#
PROVIDER=""
DISPLAY_ARGS=()
INSTALL_HOOKS=1
INSTALL_CLI=1
SOCKET_ARG=()

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

When invoked with no options, installs the `tmux-ai-status` CLI into ~/.local/bin,
registers managed tmux hooks on the running tmux server, links local config.yaml
(if present), and installs all detected AI CLI providers (antigravity, codex, claude).

Options:
  --provider <name>   Install native AI provider (supported: antigravity, codex, claude, all)
  --indicators        Enable optional tmux window status indicators (@ai_window_status)
  --session-title     Add aggregate status to terminal titles
  --pane-titles       Show provider and status in pane borders
  --no-hooks          Skip installing managed tmux lifecycle hooks (index 98)
  --no-cli            Skip installing ~/.local/bin/tmux-ai-status wrapper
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
    --no-cli)
      INSTALL_CLI=0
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

if [ "${HAS_ARGS}" -eq 0 ]; then
  PROVIDER="all"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (3.8+) is required." >&2
  exit 1
fi

PYTHON_BIN="$(command -v python3)"

"${PYTHON_BIN}" -c 'import sys; assert sys.version_info >= (3, 8)' || {
  echo "Error: Python 3.8+ is required." >&2
  exit 1
}

run_cli() {
  PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" -m tmux_ai_status.cli "$@"
}

# Resolve target tmux socket: explicit --socket > TMUX_AI_STATUS_SOCKET > $TMUX > running default server.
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

install_cli_wrapper() {
  mkdir -p "${BIN_DIR}"
  if [ -L "${CLI_LINK}" ] || { [ -e "${CLI_LINK}" ] && ! grep -qF "${MANAGED_MARKER}" "${CLI_LINK}" 2>/dev/null; }; then
    echo "Info: keeping existing non-managed CLI at ${CLI_LINK}"
    return 0
  fi
  local q_src q_py
  printf -v q_src '%q' "${SRC_DIR}"
  printf -v q_py '%q' "${PYTHON_BIN}"
  cat > "${CLI_LINK}" <<EOF
#!/usr/bin/env bash
${MANAGED_MARKER}
set -euo pipefail
PYTHONPATH=${q_src}\${PYTHONPATH:+:\${PYTHONPATH}} exec ${q_py} -m tmux_ai_status.cli "\$@"
EOF
  chmod 755 "${CLI_LINK}"
  echo "Installed CLI wrapper: ${CLI_LINK}"
  case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *)
      echo "Notice: ${BIN_DIR} is not on PATH. Add this to your shell profile:"
      echo "  export PATH=\"${BIN_DIR}:\$PATH\""
      ;;
  esac
}

if [ "${INSTALL_CLI}" -eq 1 ]; then
  install_cli_wrapper
fi

if [ -z "${TMUX_AI_STATUS_NOTIFIER_CONFIG:-}" ] && [ -f "${ROOT_DIR}/config.yaml" ] && [ ! -e "${HOME}/.config/tmux-ai-status/config.yaml" ] && [ ! -L "${HOME}/.config/tmux-ai-status/config.yaml" ]; then
  run_cli config link --path "${ROOT_DIR}/config.yaml" || true
fi

if [ "${INSTALL_HOOKS}" -eq 1 ]; then
  if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
    run_cli hooks install ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    echo "Info: no running tmux server detected (not inside tmux and no --socket given); skipping live tmux hooks."
  fi
fi

if [ ${#DISPLAY_ARGS[@]} -gt 0 ]; then
  if [ ${#SOCKET_ARG[@]} -gt 0 ] || [ -n "${TMUX:-}" ]; then
    run_cli install --no-hooks "${DISPLAY_ARGS[@]}" ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"}
  else
    echo "Info: no running tmux server detected (not inside tmux and no --socket given); skipping live display setup."
  fi
fi

if [ -n "${PROVIDER}" ]; then
  run_cli install --provider "${PROVIDER}" --no-hooks
fi

run_cli doctor ${SOCKET_ARG[@]+"${SOCKET_ARG[@]}"} || true
