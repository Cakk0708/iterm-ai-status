"""OpenAI Codex CLI provider adapter and safe ~/.codex/hooks.json management.

Supports Codex CLI's native ``hooks.json`` lifecycle hooks without touching
``config.toml``'s ``notify`` setting (preserving Codex Computer Use and other
user notification integrations).
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from tmux_ai_status.models import (
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_WAITING,
    STATE_WORKING,
    StatusEvent,
)
from tmux_ai_status.providers import managed_hooks
from tmux_ai_status.providers.base import ProviderAdapter, ProviderCapabilities, register_provider
from tmux_ai_status.tmux.client import PROVIDER_SESSION_OPTION

# Hook events registered in ~/.codex/hooks.json.
# PreToolUse is scoped via matcher to interactive question tools (e.g. request_user_input)
# so panes switch to WAITING ([?]) while awaiting user answers without spawning hooks on
# every tool call. PostToolUse transitions WAITING -> WORKING once answered/approved.
CODEX_MANAGED_EVENTS: Tuple[str, ...] = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "Interrupt",
    "Stop",
    "SessionEnd",
)

# Codex CLI enforces a 3s maximum timeout for SessionEnd and Interrupt hooks.
CODEX_EVENT_MAX_TIMEOUTS: Mapping[str, int] = {
    "SessionEnd": 3,
    "Interrupt": 3,
}
CODEX_INTERACTIVE_WAIT_TOOLS = frozenset({
    "request_user_input",
    "ask_question",
    "ask_user_question",
    "AskUserQuestion",
})
CODEX_INTERACTIVE_TOOL_MATCHER = "request_user_input|AskUserQuestion|ask_user_question|ask_question"

MANAGED_BUNDLE_DIRNAME = "tmux-ai-status"
MANAGED_COMMAND_MARKERS = (
    "tmux-ai-status/entrypoint.py",
    "tmux_ai_status.cli hook --provider codex",
    "providers/codex/scripts/entrypoint.py",
)

_REASON_TOKEN_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_SYSTEM_TAG_PREFIXES = (
    "<environment_context>",
    "<permissions",
    "<collaboration_mode>",
    "<instructions>",
    "# AGENTS.md",
)


def codex_home_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    source = os.environ if env is None else env
    override = source.get("CODEX_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def codex_hooks_path(
    hooks_path: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if hooks_path is not None:
        return Path(hooks_path).expanduser()
    return codex_home_dir(env=env) / "hooks.json"


def codex_bundle_dir(
    bundle_dir: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if bundle_dir is not None:
        return Path(bundle_dir).expanduser()
    return codex_home_dir(env=env) / "hooks" / MANAGED_BUNDLE_DIRNAME


def sanitize_reason(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip().upper().replace("-", "_").replace(" ", "_")
    if _REASON_TOKEN_RE.fullmatch(text):
        return text
    return None


def _extract_tool_name(payload: Mapping[str, Any]) -> str:
    for key in ("tool_name", "toolName"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    tool_call = payload.get("tool_call") or payload.get("toolCall")
    if isinstance(tool_call, Mapping):
        name = tool_call.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


def _is_system_boilerplate(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in _SYSTEM_TAG_PREFIXES)


def _read_recent_codex_user_inputs(transcript_path: Any, *, max_items: int = 4) -> List[str]:
    """Read bounded first + latest user messages from a Codex session JSONL file (fail-open)."""
    if not transcript_path or not isinstance(transcript_path, str):
        return []
    path = Path(transcript_path)
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            if size > 512 * 1024:
                head_lines = [handle.readline() for _ in range(40)]
                handle.seek(max(0, size - 256 * 1024))
                tail_lines = handle.read().splitlines()[1:]
                lines = head_lines + tail_lines
            else:
                lines = handle.read().splitlines()
    except OSError:
        return []

    found: List[str] = []
    for line in lines:
        if '"user"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        # Standard Codex session JSONL format:
        # {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [...]}}
        text = ""
        if obj.get("type") == "response_item":
            payload = obj.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "user":
                content = payload.get("content")
                if isinstance(content, list):
                    parts = []
                    for item in content:
                        if isinstance(item, dict) and item.get("type") in ("input_text", "text"):
                            chunk = item.get("text")
                            if isinstance(chunk, str) and chunk.strip() and not _is_system_boilerplate(chunk):
                                parts.append(chunk.strip())
                    text = "\n".join(parts).strip()
                elif isinstance(content, str) and content.strip() and not _is_system_boilerplate(content):
                    text = content.strip()
        elif obj.get("role") == "user" and isinstance(obj.get("content"), str):
            raw = obj["content"].strip()
            if raw and not _is_system_boilerplate(raw):
                text = raw

        if text:
            found.append(text[:200])

    if not found:
        return []
    if len(found) <= max_items:
        return found
    return [found[0], *found[-(max_items - 1):]]


def _extract_summary_context(payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    ctx: Dict[str, Any] = {}

    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        ctx["project"] = Path(cwd.rstrip("/")).name

    latest = ""
    for key in ("prompt", "user_prompt", "lastUserInput"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            latest = val.strip()[:240]
            break

    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    history = _read_recent_codex_user_inputs(transcript, max_items=4)
    if latest and history and history[-1].startswith(latest[:40]):
        history = history[:-1]
    if history:
        ctx["history_inputs"] = history
    if latest:
        ctx["latest_input"] = latest

    return ctx if any(k in ctx for k in ("latest_input", "history_inputs")) else None


def _extract_task_label(
    payload: Mapping[str, Any],
    *,
    summary_context: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    if summary_context and summary_context.get("latest_input"):
        return str(summary_context["latest_input"])
    for key in ("prompt", "user_prompt", "title"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if summary_context and summary_context.get("history_inputs"):
        hist = summary_context["history_inputs"]
        if isinstance(hist, list) and hist:
            return str(hist[-1])
    return None


def _is_subagent_payload(payload: Mapping[str, Any]) -> bool:
    if payload.get("is_subagent") is True:
        return True
    parent = payload.get("parent_session_id") or payload.get("root_session_id")
    sess = payload.get("session_id")
    if parent and sess and str(parent) != str(sess):
        return True
    agent_type = str(payload.get("agent_type") or "").strip().lower()
    if agent_type and agent_type not in ("main", "root", "primary", "default"):
        if "subagent" in agent_type or agent_type not in ("codex",):
            return True
    return False


class CodexProvider(ProviderAdapter):
    """OpenAI Codex CLI native lifecycle hook adapter (``~/.codex/hooks.json``)."""

    name = "codex"
    app = "codex"
    capabilities = ProviderCapabilities(waiting=True, permission_request=True, interrupt=True, error=True, session_end=True)

    def parse_hook(self, payload: Mapping[str, Any]) -> Optional[StatusEvent]:
        if not isinstance(payload, Mapping):
            raise ValueError("invalid hook payload")

        event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
        if not event:
            return None

        # Never let subagent lifecycle events overwrite the root session's pane state.
        if event in ("SubagentStart", "SubagentStop") or _is_subagent_payload(payload):
            return None

        if event == "SessionStart":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_IDLE,
                event_name=event,
            )

        if event == "SessionEnd":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_IDLE,
                event_name=event,
            )

        if event == "UserPromptSubmit":
            sctx = _extract_summary_context(payload)
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WORKING,
                event_name=event,
                task_label=_extract_task_label(payload, summary_context=sctx),
                summary_context=sctx,
            )

        if event == "PreToolUse":
            if payload.get("review_only") is True:
                return None
            if _extract_tool_name(payload) in CODEX_INTERACTIVE_WAIT_TOOLS:
                return StatusEvent(
                    provider=self.name,
                    app=self.app,
                    state=STATE_WAITING,
                    event_name=event,
                    reason="ASK_QUESTION",
                )
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WORKING,
                event_name=event,
            )

        if event in ("PostToolUse", "PreModelRequest"):
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WORKING,
                event_name=event,
            )

        if event == "PermissionRequest":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WAITING,
                event_name=event,
                reason="PERMISSION_REQUEST",
            )

        if event == "Notification":
            ntype = str(payload.get("notification_type") or "").strip().lower()
            if ntype in ("permission_prompt", "elicitation_dialog"):
                return StatusEvent(
                    provider=self.name,
                    app=self.app,
                    state=STATE_WAITING,
                    event_name=event,
                    reason=sanitize_reason(ntype),
                )
            return None

        if event == "Interrupt":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_IDLE,
                event_name=event,
                reason="USER_INTERRUPTED",
            )

        if event == "Stop":
            if payload.get("error"):
                state = STATE_ERROR
                reason = sanitize_reason(payload.get("error_type") or "ERROR")
            else:
                state = STATE_DONE
                reason = None
            sctx = _extract_summary_context(payload)
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=state,
                event_name=event,
                reason=reason,
                task_label=_extract_task_label(payload, summary_context=sctx),
                summary_context=sctx,
            )

        return None

    def hook_response(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        # Empty JSON object with exit code 0 is Codex's non-blocking allow/pass response.
        return {}

    def resolve_pane_id(
        self,
        tmux: Any,
        default_pane_id: str,
        payload: Mapping[str, Any],
    ) -> Optional[str]:
        """Resolve the real Codex TUI pane even when hooks run in shared app-server-daemon.

        Codex CLI 0.180+ executes hooks inside a shared background ``app-server-daemon``
        whose ``$TMUX_PANE`` may be stale (pointing to an earlier or closed pane). We bind
        ``session_id`` -> ``pane_id`` on the tmux pane option ``@ai_provider_session_id``
        when foreground events (``SessionStart`` / ``UserPromptSubmit``) fire, then reuse
        that binding for all background events (``Stop``, ``PermissionRequest``, etc.).
        """
        panes = tmux.list_pane_details()
        if not panes:
            return None

        event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        cwd_raw = str(payload.get("cwd") or "").strip()
        norm_cwd = _normalize_path(cwd_raw) if cwd_raw else ""
        binding_key = f"codex:{session_id}" if session_id else ""

        by_id = {p.pane_id: p for p in panes}
        codex_panes = [p for p in panes if _is_codex_pane(p)]
        attached_sessions = {c.session_id for c in tmux.list_all_clients()}

        def _is_active_attached(p: Any) -> bool:
            return bool(p.window_active and p.pane_active and p.session_id in attached_sessions)

        def _is_active_any(p: Any) -> bool:
            return bool(p.window_active and p.pane_active)

        def _cwd_matches(p: Any) -> bool:
            if not norm_cwd or not p.current_path:
                return False
            return _normalize_path(p.current_path) == norm_cwd

        pinned = [p for p in panes if binding_key and p.provider_session_id == binding_key]

        # On foreground user-initiated events, allow re-binding if the user opened/resumed
        # this session in a different currently-active Codex pane.
        if pinned:
            pinned_pane = pinned[0]
            if event in ("SessionStart", "UserPromptSubmit"):
                active_codex = [p for p in codex_panes if _is_active_attached(p)]
                active_match = [p for p in active_codex if _cwd_matches(p)] or active_codex
                if len(active_match) == 1 and active_match[0].pane_id != pinned_pane.pane_id:
                    target = active_match[0]
                    tmux.unset_pane_option(pinned_pane.pane_id, PROVIDER_SESSION_OPTION)
                    tmux.set_pane_option(target.pane_id, PROVIDER_SESSION_OPTION, binding_key)
                    return target.pane_id
            return pinned_pane.pane_id

        chosen = None
        if codex_panes:
            # 1. Active Codex pane in an attached client session with exact cwd match.
            cands = [p for p in codex_panes if _is_active_attached(p) and _cwd_matches(p)]
            if len(cands) == 1:
                chosen = cands[0]
            # 2. Active Codex pane in an attached client session (e.g. codex -C /other/dir).
            if chosen is None:
                cands = [p for p in codex_panes if _is_active_attached(p)]
                if len(cands) == 1:
                    chosen = cands[0]
            # 3. Active Codex pane in any session matching cwd.
            if chosen is None:
                cands = [p for p in codex_panes if _is_active_any(p) and _cwd_matches(p)]
                if len(cands) == 1:
                    chosen = cands[0]
            # 4. Direct non-daemon execution where $TMUX_PANE itself is a live Codex pane.
            if chosen is None and default_pane_id in by_id and _is_codex_pane(by_id[default_pane_id]):
                chosen = by_id[default_pane_id]
            # 5. Unbound Codex pane matching cwd (unambiguous).
            if chosen is None and norm_cwd:
                cands = [p for p in codex_panes if _cwd_matches(p) and not p.provider_session_id]
                if len(cands) == 1:
                    chosen = cands[0]
            # 6. Any single Codex pane matching cwd.
            if chosen is None and norm_cwd:
                cands = [p for p in codex_panes if _cwd_matches(p)]
                if len(cands) == 1:
                    chosen = cands[0]
            # 7. Single live Codex pane on the server.
            if chosen is None and len(codex_panes) == 1:
                chosen = codex_panes[0]

        if chosen is None:
            if default_pane_id in by_id:
                chosen = by_id[default_pane_id]
            else:
                return None

        if binding_key:
            tmux.set_pane_option(chosen.pane_id, PROVIDER_SESSION_OPTION, binding_key)
        return chosen.pane_id


def _normalize_path(raw: str) -> str:
    try:
        return os.path.realpath(raw)
    except OSError:
        return raw.rstrip("/")


def _is_codex_pane(pane: Any) -> bool:
    return "codex" in str(getattr(pane, "current_command", "") or "").lower()


def codex_hooks_status(
    hooks_path: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Inspect Codex CLI hooks.json for managed tmux-ai-status handlers."""
    path = codex_hooks_path(hooks_path, env=env)
    return managed_hooks.hooks_status(path, MANAGED_COMMAND_MARKERS)


def install_codex_hooks(
    *,
    command: Optional[str] = None,
    entrypoint_path: Optional[Path] = None,
    hooks_path: Optional[Path] = None,
    events: Tuple[str, ...] = CODEX_MANAGED_EVENTS,
    timeout: int = 5,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, List[str], Optional[Path]]:
    """Idempotently register tmux-ai-status hooks in ~/.codex/hooks.json.

    Preserves all existing user hooks and creates a timestamped backup when
    updating an existing file.
    """
    path = codex_hooks_path(hooks_path, env=env)
    if command is None:
        if entrypoint_path is None:
            entrypoint_path = codex_bundle_dir(env=env) / "entrypoint.py"
        command = f"python3 {shlex.quote(str(entrypoint_path))} --hook"

    return managed_hooks.install_hooks(
        path, MANAGED_COMMAND_MARKERS, command, events, {"PreToolUse": CODEX_INTERACTIVE_TOOL_MATCHER},
        CODEX_EVENT_MAX_TIMEOUTS, timeout,
    )


def uninstall_codex_hooks(
    *,
    hooks_path: Optional[Path] = None,
    bundle_dir: Optional[Path] = None,
    remove_bundle: bool = True,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, int, Optional[Path]]:
    """Precisely remove only tmux-ai-status entries from ~/.codex/hooks.json."""
    path = codex_hooks_path(hooks_path, env=env)
    bundle = (bundle_dir or codex_bundle_dir(env=env)) if remove_bundle else None
    return managed_hooks.uninstall_hooks(path, MANAGED_COMMAND_MARKERS, bundle)


register_provider(CodexProvider(), "codex-cli")
