"""Unified zero-dependency YAML + .env configuration loader for tmux-ai-status.

Supports a single human-readable ``config.yaml`` (with comments) alongside a
git-ignored ``.env`` file for API keys, while remaining 100% backward-compatible
with legacy ``~/.config/tmux-ai-status/notifier.json`` and ``summarizer.json``.

Resolution order for unified config:
1. Explicit path argument
2. ``TMUX_AI_STATUS_CONFIG`` environment variable (e.g. ``./config.dev.yaml``)
3. Project root ``config.yaml`` / ``config.yml`` (when running from a repo checkout)
4. ``~/.config/tmux-ai-status/config.yaml`` / ``config.yml``

Resolution order for environment variables (highest priority wins):
1. Process environment (``os.environ`` / explicit ``env`` mapping)
2. ``TMUX_AI_STATUS_ENV_FILE`` (if set)
3. ``.env`` next to the active unified config file (e.g. repo root ``.env``)
4. ``~/.config/tmux-ai-status/.env``
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "tmux-ai-status"
DEFAULT_UNIFIED_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_DOTENV_PATH = DEFAULT_CONFIG_DIR / ".env"

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")


def _strip_inline_comment(text: str) -> str:
    """Strip unquoted ``# ...`` comment from a YAML or .env value."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or text[idx - 1].isspace():
                return text[:idx].rstrip()
    return text.rstrip()


def _unquote(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        inner = val[1:-1]
        if val[0] == '"':
            inner = (
                inner.replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
        return inner
    return val


def parse_dotenv(text: str) -> Dict[str, str]:
    """Parse standard ``.env`` content (supports ``export``, quotes, and comments)."""
    result: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        cleaned = _strip_inline_comment(val.strip())
        result[key] = _unquote(cleaned)
    return result


def _parse_scalar(raw: str) -> Any:
    val = _strip_inline_comment(raw.strip())
    if not val:
        return ""
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return _unquote(val)
    low = val.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.fullmatch(val):
        return int(val)
    if _FLOAT_RE.fullmatch(val):
        return float(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_inline_list(inner)]
    if val == "{}":
        return {}
    return val


def _split_inline_list(inner: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == "," and not in_single and not in_double:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _preprocess_yaml_lines(text: str) -> List[Tuple[int, str]]:
    lines: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        stripped_left = raw.lstrip(" ")
        if stripped_left.startswith("#"):
            continue
        indent = len(raw) - len(stripped_left)
        content = _strip_inline_comment(stripped_left)
        if content:
            lines.append((indent, content))
    return lines


def _split_yaml_kv(line: str) -> Optional[Tuple[str, str]]:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(line) or line[idx + 1].isspace():
                key = _unquote(line[:idx].strip())
                val = line[idx + 1 :].strip()
                return key, val
    return None


def _parse_yaml_block(lines: List[Tuple[int, str]], start: int, min_indent: int) -> Tuple[Any, int]:
    if start >= len(lines):
        return {}, start
    first_indent, first_content = lines[start]
    if first_indent < min_indent:
        return {}, start

    if first_content == "-" or first_content.startswith("- "):
        items: List[Any] = []
        idx = start
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < first_indent:
                break
            if indent > first_indent:
                break
            if not (content == "-" or content.startswith("- ")):
                break
            rest = content[1:].strip()
            if rest:
                items.append(_parse_scalar(rest))
                idx += 1
            else:
                nested, idx = _parse_yaml_block(lines, idx + 1, first_indent + 1)
                items.append(nested)
        return items, idx

    mapping: Dict[str, Any] = {}
    idx = start
    while idx < len(lines):
        indent, content = lines[idx]
        if indent < first_indent:
            break
        if indent > first_indent:
            idx += 1
            continue
        kv = _split_yaml_kv(content)
        if kv is None:
            idx += 1
            continue
        key, val = kv
        if val:
            mapping[key] = _parse_scalar(val)
            idx += 1
        else:
            if idx + 1 < len(lines) and lines[idx + 1][0] > first_indent:
                nested, idx = _parse_yaml_block(lines, idx + 1, lines[idx + 1][0])
                mapping[key] = nested
            else:
                mapping[key] = None
                idx += 1
    return mapping, idx


def parse_yaml_stdlib(text: str) -> Any:
    """Zero-dependency parser for the YAML subset used in tmux-ai-status configs."""
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    lines = _preprocess_yaml_lines(text)
    if not lines:
        return {}
    parsed, _ = _parse_yaml_block(lines, 0, lines[0][0])
    return parsed


def parse_yaml(text: str) -> Any:
    """Parse YAML using PyYAML if installed, otherwise fall back to stdlib parser."""
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return {} if loaded is None else loaded
    except ImportError:
        return parse_yaml_stdlib(text)


def load_config_file(path: Path) -> Dict[str, Any]:
    """Load a JSON or YAML configuration file into a dict (empty dict on error)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            parsed = json.loads(text)
        else:
            parsed = parse_yaml(text)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def detect_repo_root() -> Optional[Path]:
    """Return the repository root when running from a source checkout, else None."""
    # src/tmux_ai_status/core/config.py -> parents[3] is repo root.
    try:
        candidate = Path(__file__).resolve().parents[3]
    except IndexError:
        return None
    if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "tmux_ai_status").is_dir():
        return candidate
    return None


def resolve_unified_config_path(
    explicit: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
) -> Optional[Path]:
    """Locate the active unified ``config.yaml`` if one exists."""
    if explicit is not None:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None

    source = os.environ if env is None else env
    override = source.get("TMUX_AI_STATUS_CONFIG", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_file() else None

    candidates: List[Path] = []
    if cwd is not None:
        candidates.extend([cwd / "config.yaml", cwd / "config.yml"])
    repo_root = detect_repo_root()
    if repo_root is not None:
        candidates.extend([repo_root / "config.yaml", repo_root / "config.yml"])
    candidates.extend([
        DEFAULT_CONFIG_DIR / "config.yaml",
        DEFAULT_CONFIG_DIR / "config.yml",
    ])

    seen = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.is_file():
            return cand
    return None


def discover_dotenv_files(
    *,
    config_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    include_defaults: bool = True,
) -> List[Path]:
    """Return existing ``.env`` files ordered from lowest to highest precedence."""
    source = os.environ if env is None else env
    ordered: List[Path] = []
    if include_defaults:
        ordered.append(DEFAULT_DOTENV_PATH)
        repo_root = detect_repo_root()
        if repo_root is not None:
            ordered.append(repo_root / ".env")
    if config_path is not None:
        ordered.append(Path(config_path).expanduser().parent / ".env")
    explicit_env = source.get("TMUX_AI_STATUS_ENV_FILE", "").strip()
    if explicit_env:
        ordered.append(Path(explicit_env).expanduser())

    unique: List[Path] = []
    seen = set()
    for p in ordered:
        try:
            resolved = str(p.resolve()) if p.exists() else str(p)
        except OSError:
            resolved = str(p)
        if resolved in seen:
            continue
        seen.add(resolved)
        if p.is_file():
            unique.append(p)
    return unique


def load_effective_env(
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    include_defaults: bool = True,
) -> Tuple[Dict[str, str], List[Path]]:
    """Merge ``.env`` files with process env (process env always takes precedence)."""
    base_env = dict(os.environ if env is None else env)
    merged: Dict[str, str] = {}
    loaded_files: List[Path] = []
    for path in discover_dotenv_files(
        config_path=config_path,
        env=base_env,
        include_defaults=include_defaults,
    ):
        try:
            parsed = parse_dotenv(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        merged.update(parsed)
        loaded_files.append(path)
    merged.update(base_env)
    return merged, loaded_files


def load_unified_section(
    section: str,
    *,
    explicit_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Path]]:
    """Load a named top-level section (``notifier`` / ``summarizer``) from unified YAML."""
    path = resolve_unified_config_path(explicit_path, env=env)
    if path is None:
        return None, None
    data = load_config_file(path)
    sec = data.get(section)
    if isinstance(sec, dict):
        return sec, path
    return None, path


DEFAULT_CONFIG_YAML_TEMPLATE = """\
# tmux-ai-status 统一配置文件（零依赖 YAML，支持注释）
# 密钥请放在同目录或 ~/.config/tmux-ai-status/.env 中，不要写入本文件。

notifier:
  enabled: true
  # 通知模式: silent | tone | sound | tts | tone+tts | sound+tts | custom
  mode: tone
  # 当前正在查看的窗口策略: inherit | silent | tone | sound | tts
  foreground_mode: tone
  # 电脑静音时自动跳过 TTS 与本地音频播报（不消耗火山 API 额度）
  respect_system_mute: true
  # 接管静音 tmux 原始响铃（卸载时自动恢复）
  silence_bell: true
  volume: 0.5
  cooldown_seconds: 3.0
  notify_states: [done, waiting, error]

  # 按状态分别指定模式（未配置的状态沿用上面的 mode）
  state_modes:
    done: tone
    waiting: tone
    error: tts

  # 轻量化“嘀”声预设: rise | double | fall | single | soft | crisp | triple
  # 也支持自定义频段: "880:55,0:25,1175:80"
  tones:
    done: rise
    waiting: double
    error: fall

  # TTS 后端: say (macOS 原生) | volc (火山豆包 Seed-TTS 3.0)
  tts_provider: say
  voice: Tingting
  rate: 210
  volc_tts:
    # API Key 与音色 ID 建议写在 .env 中 (VOLC_TTS_API_KEY / VOLC_TTS_VOICE_ID)
    model_id: doubao-seed-tts-3.0
    speed: 1.0
    fallback_to_say: true

summarizer:
  enabled: false
  provider: deepseek
  model: deepseek-chat
  # API Key 建议写在 .env 中 (DEEPSEEK_API_KEY)
  max_chars: 8
  timeout_seconds: 8.0
"""

DEFAULT_DOTENV_TEMPLATE = """\
# tmux-ai-status 本地密钥文件（已加入 .gitignore，权限建议 0600）

# 火山豆包 Seed-TTS 3.0（仅在 tts_provider: volc 时需要）
# VOLC_TTS_API_KEY=
# VOLC_TTS_VOICE_ID=

# DeepSeek / OpenAI 兼容接口（仅在 summarizer.enabled: true 时需要）
# DEEPSEEK_API_KEY=
"""


def write_template_file(path: Path, content: str, *, force: bool = False, mode: int = 0o644) -> Tuple[Path, bool]:
    target = Path(path).expanduser()
    if target.exists() and not force:
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return target, True


def update_yaml_section_bool(path: Path, section: str, key: str, value: bool) -> bool:
    """In-place toggle of a boolean key under a top-level YAML section, preserving comments."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return False
    val_str = "true" if value else "false"
    in_section = False
    section_indent = 0
    sec_re = re.compile(rf"^(\s*){re.escape(section)}\s*:\s*(?:#.*)?$")
    key_re = re.compile(rf"^(\s+){re.escape(key)}\s*:\s*(?:true|false|yes|no)(\s*(?:#.*)?)$", re.IGNORECASE)
    updated = False
    out: List[str] = []
    for line in lines:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if not in_section:
            m = sec_re.match(line.rstrip("\r\n"))
            if m and len(m.group(1)) == 0:
                in_section = True
                section_indent = 0
            out.append(line)
            continue
        if stripped.strip() and not stripped.startswith("#") and indent <= section_indent:
            in_section = False
            out.append(line)
            continue
        if not updated:
            km = key_re.match(line.rstrip("\r\n"))
            if km:
                nl = "\n" if line.endswith("\n") else ""
                out.append(f"{km.group(1)}{key}: {val_str}{km.group(2)}{nl}")
                updated = True
                continue
        out.append(line)
    if not updated:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(out)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True
