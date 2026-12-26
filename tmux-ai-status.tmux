#!/usr/bin/env bash
# TPM entrypoint for tmux-ai-status.
# Safe and idempotent: never modifies ~/.tmux.conf, status-right, or allow-passthrough.
set -u

CURRENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${CURRENT_DIR}/src"

if ! command -v python3 >/dev/null 2>&1; then
  exit 0
fi

TMUX_BIN="${TMUX_BIN:-$(command -v tmux 2>/dev/null || true)}"
if [ -z "${TMUX_BIN}" ]; then
  exit 0
fi

# Resolve the target tmux server socket (honors TMUX_AI_STATUS_SOCKET or current TMUX env).
SOCKET_PATH="${TMUX_AI_STATUS_SOCKET:-}"
if [ -z "${SOCKET_PATH}" ] && [ -n "${TMUX:-}" ]; then
  SOCKET_PATH="${TMUX%%,*}"
fi
if [ -z "${SOCKET_PATH}" ]; then
  SOCKET_PATH="$("${TMUX_BIN}" display-message -p '#{socket_path}' 2>/dev/null || true)"
fi
if [ -z "${SOCKET_PATH}" ]; then
  exit 0
fi

get_tmux_option() {
  local option="$1"
  local default_value="$2"
  local value
  value="$("${TMUX_BIN}" -S "${SOCKET_PATH}" show-options -gv "${option}" 2>/dev/null || true)"
  if [ -z "${value}" ]; then
    printf '%s' "${default_value}"
  else
    printf '%s' "${value}"
  fi
}

HOOKS_OPT="$(get_tmux_option '@ai-status-hooks' 'on')"
INDICATORS_OPT="$(get_tmux_option '@ai-status-window-indicators' 'off')"
ASCII_OPT="$(get_tmux_option '@ai-status-ascii' 'off')"

if [ "${HOOKS_OPT}" = "on" ]; then
  PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
    python3 -m tmux_ai_status.cli hooks install --socket "${SOCKET_PATH}" >/dev/null 2>&1 || true
fi

if [ "${INDICATORS_OPT}" = "on" ]; then
  if [ "${ASCII_OPT}" = "on" ]; then
    PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
      python3 -m tmux_ai_status.cli indicators enable --socket "${SOCKET_PATH}" --ascii >/dev/null 2>&1 || true
  else
    PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
      python3 -m tmux_ai_status.cli indicators enable --socket "${SOCKET_PATH}" >/dev/null 2>&1 || true
  fi
fi

for option in session-title pane-titles; do
  if [ "$(get_tmux_option "@ai-status-${option}" 'off')" = "on" ]; then
    command_name="titles"
    if [ "${option}" = "pane-titles" ]; then command_name="pane-titles"; fi
    PYTHONPATH="${SRC_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
      python3 -m tmux_ai_status.cli "${command_name}" enable --socket "${SOCKET_PATH}" >/dev/null 2>&1 || true
  fi
done
