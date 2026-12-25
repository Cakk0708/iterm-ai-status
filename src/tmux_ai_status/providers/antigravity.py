"""Antigravity CLI (AGY) provider adapter and safe legacy global hook migration."""
from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from tmux_ai_status.models import (
    STATE_BACKGROUND,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_WORKING,
    StatusEvent,
)
from tmux_ai_status.providers.base import ProviderAdapter, register_provider

LEGACY_GROUP = "iterm2-tmux-status"
EVENTS = ("SessionStart", "PreInvocation", "Stop")
CONFIG_DIR = Path.home() / ".gemini" / "config"
LEGACY_FILE = CONFIG_DIR / "hooks.json"
LEGACY_SCRIPT = CONFIG_DIR / "agy-iterm-status.py"

NORMAL_STOP_REASONS = frozenset({
    "NO_TOOL_CALL",
    "TERMINAL_STEP_TYPE",
    "TERMINAL_CUSTOM_HOOK",
    "INJECTED_RESPONSE",
})
_REASON_TOKEN_RE = re.compile(r"^[A-Z0-9_]{1,64}$")


def legacy_group(data: Any, legacy_script: Path = LEGACY_SCRIPT) -> Optional[Dict[str, Any]]:
    group = data.get(LEGACY_GROUP) if isinstance(data, dict) else None
    if not isinstance(group, dict):
        return None
    # Only recognize the exact earlier adapter; never disable an unrelated group.
    for event in EVENTS:
        handlers = group.get(event)
        if not isinstance(handlers, list) or not handlers:
            return None
        for handler in handlers:
            if not isinstance(handler, dict):
                return None
            try:
                args = shlex.split(handler.get("command", ""))
            except (TypeError, ValueError):
                return None
            if str(legacy_script) not in args or "--hook" not in args:
                return None
    return group


def legacy_enabled(
    legacy_file: Path = LEGACY_FILE,
    legacy_script: Path = LEGACY_SCRIPT,
) -> bool:
    try:
        group = legacy_group(
            json.loads(legacy_file.read_text(encoding="utf-8")),
            legacy_script=legacy_script,
        )
        return group is not None and group.get("enabled", True) is not False
    except (OSError, ValueError):
        return False


def set_legacy_enabled(
    enabled: bool,
    *,
    legacy_file: Path = LEGACY_FILE,
    legacy_script: Path = LEGACY_SCRIPT,
) -> str:
    if not legacy_file.exists():
        return "没有旧版全局 Hook，无需迁移。"
    data = json.loads(legacy_file.read_text(encoding="utf-8"))
    group = legacy_group(data, legacy_script=legacy_script)
    if group is None:
        if isinstance(data, dict) and LEGACY_GROUP in data:
            raise ValueError("存在无法确认来源的同名 Hook，未修改。")
        return "没有旧版全局 Hook，无需迁移。"
    if (group.get("enabled", True) is not False) == enabled:
        return "旧版 Hook 已处于目标状态。"

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = legacy_file.with_name("hooks.json.bak-" + stamp)
    shutil.copy2(legacy_file, backup)
    group["enabled"] = enabled
    fd, tmp = tempfile.mkstemp(dir=legacy_file.parent, prefix=".hooks.json.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, stat.S_IMODE(legacy_file.stat().st_mode))
        os.replace(tmp, legacy_file)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return (
        "旧版 Hook 已"
        + ("启用" if enabled else "停用")
        + "；备份："
        + str(backup)
        + "\n请在任务结束后重新启动 AGY，避免当前已加载的旧 Hook 继续执行。"
    )


def sanitize_reason(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if _REASON_TOKEN_RE.fullmatch(text):
        return text
    return None


def fetch_conversation_label(
    conversation_id: str,
    *,
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 0.25,
) -> Optional[str]:
    """Query the local AGY language server for the conversation's short AI title/summary.

    Strictly fail-open with a tight timeout so hooks are never delayed or broken.
    """
    if not conversation_id:
        return None
    source = os.environ if env is None else env
    address = source.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = source.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not address or not csrf:
        return None
    url = f"http://{address}/product.v1.ConversationService/GetConversation"
    body = json.dumps({"conversationId": conversation_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(data, dict):
        return None
    annotations = data.get("annotations")
    if isinstance(annotations, dict):
        title = str(annotations.get("title") or "").strip()
        if title:
            return title
    state = data.get("state")
    if isinstance(state, dict):
        summary = str(state.get("summary") or "").strip()
        if summary:
            return summary
    return None


def _extract_task_label(
    payload: Mapping[str, Any],
    *,
    fetch_title_fn=fetch_conversation_label,
) -> Optional[str]:
    # 1. Prefer AGY's own concise AI-generated / custom conversation title when available.
    convo_id = str(payload.get("conversationId") or "").strip()
    if convo_id and fetch_title_fn is not None:
        title = fetch_title_fn(convo_id)
        if title:
            return title
    # 2. Instant fallback on Turn 1 before AGY generates a title: latest user input.
    for key in ("conversationTitle", "title", "lastUserInput", "prompt"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


class AntigravityProvider(ProviderAdapter):
    """Antigravity CLI (AGY) native lifecycle hook adapter."""

    name = "antigravity"
    app = "agy"

    def __init__(self, check_legacy_fn=None, fetch_title_fn=fetch_conversation_label):
        self._check_legacy_fn = check_legacy_fn or legacy_enabled
        self._fetch_title_fn = fetch_title_fn

    def parse_hook(self, payload: Mapping[str, Any]) -> Optional[StatusEvent]:
        if not isinstance(payload, Mapping):
            raise ValueError("invalid hook payload")

        # A subagent's Stop/PreInvocation must not replace the root agent's state.
        root = payload.get("rootConversationId")
        convo = payload.get("conversationId")
        if root and convo and root != convo:
            return None

        event = str(payload.get("hookEventName", ""))
        if event == "SessionStart":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_IDLE,
                event_name=event,
            )
        if event == "PreInvocation":
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WORKING,
                event_name=event,
                task_label=_extract_task_label(payload, fetch_title_fn=self._fetch_title_fn),
            )
        if event != "Stop":
            return None

        reason_raw = str(payload.get("terminationReason", ""))
        reason_safe = sanitize_reason(reason_raw)
        fully_idle = payload.get("fullyIdle")

        if reason_raw == "ERROR" or payload.get("error") or reason_raw.startswith("MAX_"):
            state = STATE_ERROR
        elif fully_idle is False:
            # Async work still live: keep working/background, never report false done.
            state = STATE_BACKGROUND
        elif reason_raw == "USER_CANCELED":
            state = STATE_IDLE
        elif reason_raw in NORMAL_STOP_REASONS and fully_idle is True:
            state = STATE_DONE
        else:
            # Unknown stop reason is not reliable evidence that the turn finished.
            state = STATE_IDLE

        return StatusEvent(
            provider=self.name,
            app=self.app,
            state=state,
            event_name=event,
            reason=reason_safe,
            fully_idle=fully_idle if isinstance(fully_idle, bool) else None,
            task_label=_extract_task_label(payload, fetch_title_fn=self._fetch_title_fn),
        )

    def hook_response(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        if isinstance(payload, Mapping) and str(payload.get("hookEventName", "")) == "Stop":
            return {"decision": "stop"}
        return {}

    def should_skip_delivery(self) -> Optional[str]:
        if self._check_legacy_fn():
            return "legacy_hook_enabled"
        return None


register_provider(AntigravityProvider(), "agy")
