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
    STATE_WAITING,
    STATE_WORKING,
    StatusEvent,
)
from tmux_ai_status.providers.base import ProviderAdapter, ProviderCapabilities, register_provider

LEGACY_GROUP = "iterm2-tmux-status"
EVENTS = ("SessionStart", "PreInvocation", "Stop")
INTERACTIVE_WAIT_TOOLS = frozenset({"ask_question"})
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


def _extract_tool_name(payload: Mapping[str, Any]) -> str:
    tool_call = payload.get("toolCall") or payload.get("tool_call")
    if isinstance(tool_call, Mapping):
        name = tool_call.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    for key in ("toolName", "tool_name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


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


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _clean_user_input(raw: str) -> str:
    text = raw.strip()
    match = _USER_REQUEST_RE.search(text)
    if match:
        text = match.group(1).strip()
    else:
        text = re.sub(r"^<USER_REQUEST>\s*", "", text)
        text = re.sub(r"\s*</USER_REQUEST>.*$", "", text, flags=re.DOTALL).strip()
    return text


def _read_recent_user_inputs(transcript_path: Any, *, max_items: int = 4) -> list[str]:
    """Read bounded first + latest USER_INPUT entries from AGY transcript.jsonl (fail-open)."""
    if not transcript_path or not isinstance(transcript_path, str):
        return []
    path = Path(transcript_path)
    if not path.is_file():
        return []
    try:
        # Cap read to avoid large I/O if a transcript ever grew huge.
        size = path.stat().st_size
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            if size > 512 * 1024:
                head_lines = [handle.readline() for _ in range(30)]
                handle.seek(max(0, size - 256 * 1024))
                tail_lines = handle.read().splitlines()[1:]
                lines = head_lines + tail_lines
            else:
                lines = handle.read().splitlines()
    except OSError:
        return []

    found: list[str] = []
    for line in lines:
        if "USER_INPUT" not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "USER_INPUT":
            continue
        content = obj.get("content")
        if isinstance(content, str):
            cleaned = _clean_user_input(content)
            if cleaned:
                found.append(cleaned[:200])

    if not found:
        return []
    if len(found) <= max_items:
        return found
    # Keep the opening goal plus the latest turns for multi-turn context continuity.
    return [found[0], *found[-(max_items - 1):]]


def _extract_summary_context(
    payload: Mapping[str, Any],
    *,
    fetch_title_fn=fetch_conversation_label,
) -> Optional[Dict[str, Any]]:
    ctx: Dict[str, Any] = {}

    ws_paths = payload.get("workspacePaths")
    project_path = ""
    if isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str):
        project_path = ws_paths[0]
    elif isinstance(payload.get("cwd"), str):
        project_path = str(payload.get("cwd"))
    if project_path:
        ctx["project"] = Path(project_path.rstrip("/")).name

    convo_id = str(payload.get("conversationId") or "").strip()
    if convo_id and fetch_title_fn is not None:
        title = fetch_title_fn(convo_id)
        if title:
            ctx["conversation_title"] = title[:120]

    latest = ""
    for key in ("lastUserInput", "prompt"):
        val = payload.get(key)
        if isinstance(val, str):
            cleaned = _clean_user_input(val)
            if cleaned:
                latest = cleaned[:240]
                break

    history = _read_recent_user_inputs(payload.get("transcriptPath"), max_items=4)
    if not latest and history:
        latest = history[-1][:240]
        history = history[:-1]
    elif latest and history and history[-1].startswith(latest[:40]):
        history = history[:-1]
    if history:
        ctx["history_inputs"] = history
    if latest:
        ctx["latest_input"] = latest

    return ctx if any(k in ctx for k in ("latest_input", "history_inputs", "conversation_title")) else None


def _extract_task_label(
    payload: Mapping[str, Any],
    *,
    summary_context: Optional[Mapping[str, Any]] = None,
    fetch_title_fn=fetch_conversation_label,
) -> Optional[str]:
    if summary_context:
        if summary_context.get("conversation_title"):
            return str(summary_context["conversation_title"])
        if summary_context.get("latest_input"):
            return str(summary_context["latest_input"])
    convo_id = str(payload.get("conversationId") or "").strip()
    if convo_id and fetch_title_fn is not None:
        title = fetch_title_fn(convo_id)
        if title:
            return title
    for key in ("conversationTitle", "title", "lastUserInput", "prompt"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


class AntigravityProvider(ProviderAdapter):
    """Antigravity CLI (AGY) native lifecycle hook adapter."""

    name = "antigravity"
    app = "agy"
    capabilities = ProviderCapabilities(waiting=True, background=True, interrupt=True, error=True)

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
            sctx = _extract_summary_context(payload, fetch_title_fn=self._fetch_title_fn)
            return StatusEvent(
                provider=self.name,
                app=self.app,
                state=STATE_WORKING,
                event_name=event,
                task_label=_extract_task_label(payload, summary_context=sctx, fetch_title_fn=self._fetch_title_fn),
                summary_context=sctx,
            )
        if event == "PreToolUse":
            if _extract_tool_name(payload) in INTERACTIVE_WAIT_TOOLS:
                return StatusEvent(
                    provider=self.name,
                    app=self.app,
                    state=STATE_WAITING,
                    event_name=event,
                    reason="ASK_QUESTION",
                )
            return None
        if event == "PostToolUse":
            if _extract_tool_name(payload) in INTERACTIVE_WAIT_TOOLS:
                return StatusEvent(
                    provider=self.name,
                    app=self.app,
                    state=STATE_WORKING,
                    event_name=event,
                )
            return None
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

        sctx = _extract_summary_context(payload, fetch_title_fn=self._fetch_title_fn)
        return StatusEvent(
            provider=self.name,
            app=self.app,
            state=state,
            event_name=event,
            reason=reason_safe,
            fully_idle=fully_idle if isinstance(fully_idle, bool) else None,
            task_label=_extract_task_label(payload, summary_context=sctx, fetch_title_fn=self._fetch_title_fn),
            summary_context=sctx,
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
