"""Optional async OpenAI-compatible (DeepSeek default) window title summarizer.

Design constraints:
- Dedicated local config file: ``~/.config/tmux-ai-status/summarizer.json`` (mode 0600).
- Zero third-party dependencies (Python stdlib ``urllib.request`` only).
- Never blocks the AGY hook hot path: spawns a detached background worker passing
  context via a self-deleting 0600 temp file (never on argv/ps).
- Never logs API keys, user prompts, or model responses.
- Enforces <= ``max_chars`` (default 8) clean titles and respects manual window names.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from tmux_ai_status.core.config import (
    load_config_file,
    load_effective_env,
    load_unified_section,
)
from tmux_ai_status.tmux.client import TmuxClient, TmuxError
from tmux_ai_status.tmux.status_line import (
    AUTO_NAME_OPTION,
    GENERIC_WINDOW_NAMES,
    is_auto_rename_enabled,
)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "tmux-ai-status" / "summarizer.json"
DEFAULT_BASE_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_MAX_CHARS = 8
DEFAULT_TIMEOUT_SECONDS = 8.0
SUMMARY_RUN_OPTION = "@ai_summary_run_id"
SUMMARY_INPUT_HASH_OPTION = "@ai_summary_input_hash"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_STRIP_PUNCT_RE = re.compile(r"[\"'`“”‘’「」『』《》【】\[\]()（）{}#<>:：;；,.，。!！?？\n\r\t]+")


@dataclass(frozen=True)
class SummarizerConfig:
    enabled: bool = False
    provider: str = "deepseek"
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    api_key: str = ""
    max_chars: int = DEFAULT_MAX_CHARS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    config_path: Path = DEFAULT_CONFIG_PATH

    @property
    def is_ready(self) -> bool:
        return bool(self.enabled and self.api_key and self.base_url and self.model)

    def to_template_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key": self.api_key,
            "max_chars": self.max_chars,
            "timeout_seconds": self.timeout_seconds,
        }


def resolve_config_path(
    explicit: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if explicit is not None:
        return Path(explicit)
    source = os.environ if env is None else env
    override = source.get("TMUX_AI_STATUS_SUMMARIZER_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_CONFIG_PATH


def load_summarizer_config(
    config_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> SummarizerConfig:
    raw_env = os.environ if env is None else env
    explicit_override = config_path is not None or bool(
        raw_env.get("TMUX_AI_STATUS_SUMMARIZER_CONFIG", "").strip()
    )

    if explicit_override:
        path = resolve_config_path(config_path, env=raw_env)
        source, _ = load_effective_env(
            env=raw_env,
            config_path=path,
            include_defaults=(env is None and not raw_env.get("TMUX_AI_STATUS_SUMMARIZER_CONFIG")),
        )
        if not path.exists():
            return SummarizerConfig(enabled=False, config_path=path)
        raw = load_config_file(path)
        if isinstance(raw.get("summarizer"), dict):
            raw = raw["summarizer"]
    else:
        sec, unified_path = load_unified_section("summarizer", env=raw_env)
        if sec is not None and unified_path is not None:
            path = unified_path
            raw = sec
            source, _ = load_effective_env(env=raw_env, config_path=unified_path, include_defaults=True)
        else:
            path = DEFAULT_CONFIG_PATH
            source, _ = load_effective_env(env=raw_env, config_path=path, include_defaults=True)
            if not path.exists():
                return SummarizerConfig(enabled=False, config_path=path)
            raw = load_config_file(path)

    if not isinstance(raw, dict) or not raw:
        return SummarizerConfig(enabled=False, config_path=path)

    api_key = str(raw.get("api_key") or "").strip()
    if not api_key:
        # Optional convenience fallback if user keeps the key in an env var.
        key_env = str(raw.get("api_key_env") or "DEEPSEEK_API_KEY").strip()
        if key_env:
            api_key = source.get(key_env, "").strip()

    try:
        max_chars = max(2, min(20, int(raw.get("max_chars", DEFAULT_MAX_CHARS))))
    except (TypeError, ValueError):
        max_chars = DEFAULT_MAX_CHARS
    try:
        timeout = max(1.0, min(30.0, float(raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS

    return SummarizerConfig(
        enabled=bool(raw.get("enabled", False)),
        provider=str(raw.get("provider") or "deepseek").strip() or "deepseek",
        base_url=str(raw.get("base_url") or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL,
        model=str(raw.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        api_key=api_key,
        max_chars=max_chars,
        timeout_seconds=timeout,
        config_path=path,
    )


def init_summarizer_config(
    config_path: Optional[Path] = None,
    *,
    force: bool = False,
    api_key: str = "",
    enabled: Optional[bool] = None,
) -> tuple[Path, bool]:
    """Create the dedicated summarizer config file with 0600 permissions.

    Returns ``(path, created)``. Never overwrites an existing file unless ``force=True``.
    """
    path = resolve_config_path(config_path)
    if path.exists() and not force:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    is_enabled = bool(api_key) if enabled is None else bool(enabled)
    cfg = SummarizerConfig(enabled=is_enabled, api_key=api_key, config_path=path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".summarizer.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cfg.to_template_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path, True


def sanitize_summary_title(raw: Optional[str], *, max_chars: int = DEFAULT_MAX_CHARS) -> Optional[str]:
    """Normalize an LLM-returned summary into a clean <= max_chars tmux window title."""
    if not raw or not isinstance(raw, str):
        return None
    # Take first non-empty line only.
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None
    text = lines[0]
    text = _CTRL_RE.sub("", text)
    # Remove common model prefixes like "标题：" or "窗口名:"
    text = re.sub(r"^(?:标题|窗口名|总结|目标|名称)\s*[:：]\s*", "", text)
    text = _STRIP_PUNCT_RE.sub("", text)
    text = re.sub(r"\s+", "", text).strip()
    if not text:
        return None
    if len(text) > max_chars:
        text = text[:max_chars]
    return text or None


def compute_summary_fingerprint(context: Mapping[str, Any]) -> str:
    """Return a privacy-safe short SHA-256 fingerprint of the latest user input in ``context``."""
    seed = str(context.get("latest_input") or "").strip()
    if not seed:
        history = context.get("history_inputs")
        if isinstance(history, list):
            for item in reversed(history):
                candidate = str(item or "").strip()
                if candidate:
                    seed = candidate
                    break
    if not seed:
        seed = str(context.get("conversation_title") or "").strip()
    if not seed:
        return ""
    normalized = re.sub(r"\s+", " ", seed).strip()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def build_summary_messages(context: Mapping[str, Any], *, max_chars: int = DEFAULT_MAX_CHARS) -> List[Dict[str, str]]:
    system_prompt = (
        "你是终端 tmux 窗口命名助手。请结合项目名、历史上下文和最新用户输入，"
        "提炼当前正在开发或改造的核心目标，生成一个极简窗口名。\n"
        f"严格要求：\n"
        f"1. 长度严格不超过 {max_chars} 个字符（中文优先，如“状态栏去反显”“接入DS总结”“多店组织改造”）。\n"
        "2. 只输出最终窗口名本身，不要引号、标点、空格、序号或任何解释。\n"
        "3. 必须体现具体改造/排查目标，禁止输出“继续”“好的”“收到”“确认”等无意义词。\n"
        "4. 若最新输入提出了新的需求、子任务、排查目标或主题变化，请以最新输入为主并结合必要历史上下文，生成反映最新任务的新窗口名，不要机械沿用旧窗口名或初始对话标题。\n"
        "5. 仅当最新输入为单纯确认/继续/简短追问且未改变任务目标时，才依据历史上下文或当前窗口名保留原任务目标。"
    )

    lines: List[str] = []
    project = str(context.get("project") or "").strip()
    if project:
        lines.append(f"项目: {project[:60]}")
    cur_win = str(context.get("current_window_name") or "").strip()
    if cur_win and cur_win.lower() not in GENERIC_WINDOW_NAMES:
        lines.append(f"当前窗口名: {cur_win[:40]}")
    conv_title = str(context.get("conversation_title") or "").strip()
    if conv_title:
        lines.append(f"初始对话标题: {conv_title[:100]}")
    history = context.get("history_inputs") or []
    if isinstance(history, list) and history:
        lines.append("历史上下文:")
        for item in history[:4]:
            s = str(item).strip()
            if s:
                lines.append(f"- {s[:180]}")
    latest = str(context.get("latest_input") or "").strip()
    if latest:
        lines.append(f"最新输入: {latest[:240]}")

    user_content = "\n".join(lines) if lines else "通用终端任务"
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]


def request_llm_summary(
    context: Mapping[str, Any],
    config: SummarizerConfig,
    *,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> Optional[str]:
    """Call an OpenAI-compatible chat completions endpoint and return a sanitized <= max_chars title."""
    if not config.is_ready:
        return None
    messages = build_summary_messages(context, max_chars=config.max_chars)
    payload = {
        "model": config.model,
        "messages": messages,
        "max_tokens": 32,
        "temperature": 0.2,
        "stream": False,
    }
    req = urllib.request.Request(
        config.base_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    with urlopen_fn(req, timeout=config.timeout_seconds) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    choices = body.get("choices") if isinstance(body, dict) else None
    if not isinstance(choices, list) or not choices:
        return None
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return sanitize_summary_title(content, max_chars=config.max_chars)


def can_auto_rename_window(tmux: TmuxClient, window_id: str, current_window_name: str) -> bool:
    if not is_auto_rename_enabled(tmux):
        return False
    prev_auto = tmux.get_window_option(window_id, AUTO_NAME_OPTION)
    is_generic = current_window_name.strip().lower() in GENERIC_WINDOW_NAMES
    is_plugin_owned = bool(prev_auto) and current_window_name == prev_auto
    return is_generic or is_plugin_owned


def spawn_async_summary_worker(
    *,
    socket_path: str,
    window_id: str,
    run_id: str,
    context: Mapping[str, Any],
    input_hash: str = "",
    config_path: Optional[Path] = None,
    work_dir: Optional[Path] = None,
) -> bool:
    """Write context to a 0600 temp file and spawn a detached worker subprocess.

    Returns immediately (< 5ms) so AGY lifecycle hooks are never blocked.
    """
    base = Path(work_dir) if work_dir is not None else Path(tempfile.gettempdir()) / f"tmux-ai-status-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass

    job_file = base / f"summarize-{uuid.uuid4().hex[:12]}.json"
    job = {
        "socket_path": socket_path,
        "window_id": window_id,
        "run_id": run_id,
        "input_hash": input_hash,
        "context": dict(context),
        "config_path": str(config_path) if config_path is not None else None,
    }
    fd = os.open(job_file, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(job, handle, ensure_ascii=False)
    except OSError:
        try:
            os.unlink(job_file)
        except OSError:
            pass
        return False

    src_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_root}:{existing_pp}" if existing_pp else str(src_root)
    try:
        subprocess.Popen(
            [sys.executable, "-m", "tmux_ai_status.cli", "_summarize-worker", "--job-file", str(job_file)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
        return True
    except OSError:
        try:
            os.unlink(job_file)
        except OSError:
            pass
        return False


def execute_summary_job(
    job_file: Path,
    *,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> Optional[str]:
    """Read and immediately delete ``job_file``, call LLM, and rename tmux window if eligible."""
    try:
        raw = job_file.read_text(encoding="utf-8")
    except OSError:
        return None
    finally:
        try:
            os.unlink(job_file)
        except OSError:
            pass

    try:
        job = json.loads(raw)
        socket_path = str(job["socket_path"])
        window_id = str(job["window_id"])
        run_id = str(job.get("run_id") or "")
        input_hash = str(job.get("input_hash") or "")
        context = job.get("context") or {}
        cfg_path_raw = job.get("config_path")
        cfg_path = Path(cfg_path_raw) if cfg_path_raw else None
    except (KeyError, TypeError, ValueError):
        return None

    config = load_summarizer_config(cfg_path)
    if not config.is_ready:
        return None

    tmux = TmuxClient(socket_path)
    # Re-verify window still exists and hasn't been manually renamed while we waited.
    windows = tmux.list_all_windows()
    cur_name = None
    for _, _, wid, wname in windows:
        if wid == window_id:
            cur_name = wname
            break
    if cur_name is None:
        return None
    if not can_auto_rename_window(tmux, window_id, cur_name):
        return None

    # Inject current window name so LLM has latest continuity context.
    ctx = dict(context)
    ctx["current_window_name"] = cur_name

    title = request_llm_summary(ctx, config, urlopen_fn=urlopen_fn)
    if not title:
        return None

    # Re-check manual rename and newer-turn superseding right before applying.
    latest_name = None
    for _, _, wid, wname in tmux.list_all_windows():
        if wid == window_id:
            latest_name = wname
            break
    if latest_name is None or not can_auto_rename_window(tmux, window_id, latest_name):
        return None
    if input_hash:
        latest_hash = tmux.get_window_option(window_id, SUMMARY_INPUT_HASH_OPTION)
        if latest_hash and latest_hash != input_hash:
            return None

    if latest_name != title:
        tmux.rename_window(window_id, title)
    tmux.set_window_option(window_id, AUTO_NAME_OPTION, title)
    if run_id:
        tmux.set_window_option(window_id, SUMMARY_RUN_OPTION, run_id)
    if input_hash:
        tmux.set_window_option(window_id, SUMMARY_INPUT_HASH_OPTION, input_hash)
    return title
