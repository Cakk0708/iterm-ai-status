"""Claude Code command hooks. Never approve, deny, or change a user's tool calls."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from tmux_ai_status.models import (
    STATE_DONE, STATE_ERROR, STATE_IDLE, STATE_WAITING, STATE_WORKING, StatusEvent,
)
from tmux_ai_status.providers import managed_hooks
from tmux_ai_status.providers.base import ProviderAdapter, ProviderCapabilities, register_provider

BASE_EVENTS = (
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
    "PostToolUse", "PostToolUseFailure", "Stop", "SessionEnd",
)
MARKERS = ("tmux-ai-status/entrypoint.py", "tmux_ai_status.cli hook --provider claude")


def detect_version() -> str:
    try:
        result = subprocess.run(["claude", "--version"], capture_output=True, text=True,
                                timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\b\d+\.\d+\.\d+\b", result.stdout)
    return match.group() if match else ""


def capabilities_for_version(version: str) -> ProviderCapabilities:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    number = tuple(map(int, match.groups())) if match else ()
    return ProviderCapabilities(
        waiting=True, permission_request=True, session_end=True,
        error=number >= (2, 1, 78), interrupt=number >= (2, 1, 335),
    )


def _read_recent_claude_user_inputs(transcript_path: Any, *, max_items: int = 4) -> List[str]:
    """Read bounded first + latest user messages from a Claude Code JSONL transcript (fail-open)."""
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
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        if msg.get("role") != "user" and obj.get("type") != "user":
            continue
        content = msg.get("content")
        text = ""
        if isinstance(content, str) and content.strip():
            text = content.strip()
        elif isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") in ("text", "input_text"):
                    chunk = item.get("text")
                    if isinstance(chunk, str) and chunk.strip():
                        parts.append(chunk.strip())
            text = "\n".join(parts).strip()
        if text:
            found.append(text[:200])

    if not found:
        return []
    if len(found) <= max_items:
        return found
    return [found[0], *found[-(max_items - 1):]]


class ClaudeProvider(ProviderAdapter):
    name = app = "claude"
    capabilities = capabilities_for_version("")

    def parse_hook(self, payload: Mapping[str, Any]) -> Optional[StatusEvent]:
        event = payload.get("hook_event_name")
        if payload.get("agent_id") or payload.get("is_subagent") or payload.get("parent_session_id"):
            return None
        reason = None
        label = None
        context = None
        if event in ("SessionStart", "SessionEnd", "Interrupt"):
            state = STATE_IDLE
        elif event == "UserPromptSubmit":
            state = STATE_WORKING
            prompt = payload.get("prompt")
            if isinstance(prompt, str) and prompt.strip():
                label = prompt.strip()[:240]
                context = {"latest_input": label, "project": Path(str(payload.get("cwd") or "")).name}
                history = _read_recent_claude_user_inputs(
                    payload.get("transcript_path") or payload.get("transcriptPath"),
                    max_items=4,
                )
                if history and history[-1].startswith(label[:40]):
                    history = history[:-1]
                if history:
                    context["history_inputs"] = history
        elif event == "PermissionRequest":
            state, reason = STATE_WAITING, "PERMISSION_REQUEST"
        elif event == "PreToolUse" and payload.get("tool_name") == "AskUserQuestion":
            state, reason = STATE_WAITING, "ASK_QUESTION"
        elif event in ("PostToolUse", "PostToolUseFailure"):
            # A tool failure is recoverable. Only a failed turn gets an error badge.
            state = STATE_WORKING
        elif event == "StopFailure":
            state, reason = STATE_ERROR, "STOP_FAILURE"
        elif event == "Stop":
            state = STATE_DONE
        else:
            return None
        return StatusEvent(self.name, self.app, state, event, reason=reason,
                           task_label=label, summary_context=context)


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()


def claude_bundle_dir() -> Path:
    return config_dir() / "hooks" / "tmux-ai-status"


def claude_hooks_status() -> Dict[str, Any]:
    return managed_hooks.hooks_status(config_dir() / "settings.json", MARKERS)


def install_claude_hooks(*, version: Optional[str] = None) -> Tuple[Path, List[str], Optional[Path]]:
    capabilities = capabilities_for_version(detect_version() if version is None else version)
    events = BASE_EVENTS
    if capabilities.error:
        events += ("StopFailure",)
    if capabilities.interrupt:
        events += ("Interrupt",)
    entrypoint = claude_bundle_dir() / "entrypoint.py"
    return managed_hooks.install_hooks(
        config_dir() / "settings.json", MARKERS, f"python3 {shlex.quote(str(entrypoint))} --hook",
        events, {"PreToolUse": "^AskUserQuestion$"}, {"SessionEnd": 1, "Interrupt": 3},
    )


def uninstall_claude_hooks() -> Tuple[Path, int, Optional[Path]]:
    return managed_hooks.uninstall_hooks(config_dir() / "settings.json", MARKERS, claude_bundle_dir())


register_provider(ClaudeProvider(), "claude-code")
