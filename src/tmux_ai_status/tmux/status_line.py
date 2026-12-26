"""Non-destructive tmux window status indicator and task-label renaming helpers.

- Stores pre-rendered badges in ``@ai_window_status`` so tmux renders them with
  zero polling overhead.
- Never touches ``status-right`` (preserving tmux-continuum and user settings).
- Neutralizes tmux's default ``window-status-bell-style reverse`` when indicators
  are enabled so completed background windows show their badge without inverting
  the window's background color.
- Optionally renames generic shell windows (e.g. ``zsh``) to a concise task
  summary while respecting any window manually renamed by the user.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, Iterable, List, Optional

from tmux_ai_status.core.aggregator import aggregate_window, effective_bucket, render_window_badge
from tmux_ai_status.models import PaneRecord
from tmux_ai_status.tmux.client import TmuxClient

WINDOW_BADGE_OPTION = "@ai_window_status"
AUTO_NAME_OPTION = "@ai_auto_window_name"
PREV_BELL_STYLE_OPTION = "@ai_prev_bell_style"
PREV_BELL_ACTION_OPTION = "@ai_prev_bell_action"
PREV_FORMAT_OPTIONS = {
    "window-status-format": "@ai_prev_window_status_format",
    "window-status-current-format": "@ai_prev_window_status_current_format",
}
LEGACY_INDICATOR_SNIPPET = "#{?@ai_window_status, #{@ai_window_status},}"
LEGACY_SPACED_FLAGS_TOKEN = "#{?@ai_window_status, #{@ai_window_status},}#{?window_flags,#{?@ai_window_status, ,}#{window_flags}, }"
INDICATOR_FORMAT_SNIPPET = "#{?@ai_window_status,#{@ai_window_status},}"
DEFAULT_WINDOW_FORMAT = "#I:#W#{?window_flags,#{window_flags}, }"
DEFAULT_FLAGS_TOKEN = "#{?window_flags,#{window_flags}, }"
MANAGED_FLAGS_TOKEN = "#{?@ai_window_status,#{@ai_window_status},}#{?window_flags,#{window_flags}, }"

GENERIC_WINDOW_NAMES = frozenset({
    "",
    "zsh",
    "bash",
    "sh",
    "fish",
    "dash",
    "tcsh",
    "csh",
    "ksh",
    "agy",
    "claude",
    "codex",
    "gemini",
    "node",
    "python",
    "python3",
})

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_URL_RE = re.compile(r"https?://\S+")
_PATH_RE = re.compile(r"(?<!\w)(?:~|/)[A-Za-z0-9._/@-]+")
_MD_RE = re.compile(r"[`*>\[\](){}\"']+")
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?；;\r\n]+")
_FILLER_PREFIXES = (
    "请你帮我",
    "请帮我",
    "请你",
    "帮我",
    "帮忙",
    "请问",
    "现在请",
    "我现在想",
    "我想让你",
    "我想",
    "你可以",
    "麻烦",
    "please ",
    "can you ",
    "could you ",
    "help me ",
    "i want to ",
    "i need to ",
    "let's ",
)


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _truncate_display_width(text: str, max_width: int) -> str:
    if _display_width(text) <= max_width:
        return text
    budget = max(1, max_width - 1)
    out: List[str] = []
    used = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "…"


def condense_task_label(raw: Optional[str], *, max_width: int = 18) -> Optional[str]:
    """Turn a conversation title or user prompt into a compact tmux window label."""
    if not raw or not isinstance(raw, str):
        return None
    text = _ANSI_RE.sub(" ", raw)
    # Keep first non-empty line/clause if meaningful
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    text = lines[0]
    text = _URL_RE.sub(" ", text)
    # Shorten absolute paths to their basename so labels stay readable
    text = _PATH_RE.sub(lambda m: m.group(0).rstrip("/").rsplit("/", 1)[-1], text)
    text = _MD_RE.sub(" ", text)
    text = _CTRL_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" :：-—,.，。")
    if not text:
        return None

    # Split on sentence punctuation; keep first clause if substantive
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    if clauses and _display_width(clauses[0]) >= 6:
        text = clauses[0]

    # Strip conversational filler prefixes only when meaningful text remains
    changed = True
    while changed:
        changed = False
        lower = text.lower()
        for prefix in _FILLER_PREFIXES:
            if lower.startswith(prefix):
                candidate = text[len(prefix):].strip(" :：-—,.，。")
                if _display_width(candidate) >= 4:
                    text = candidate
                    changed = True
                    break

    # Prevent tmux format-string expansion inside window names
    text = re.sub(r"\s+", " ", text.replace("#", " ")).strip()
    if not text:
        return None
    return _truncate_display_width(text, max_width=max_width)


def _apply_indicator_to_format(fmt: str) -> str:
    """Insert ``@ai_window_status`` compactly before window flags (e.g. ``4:标题[✓]*``)."""
    # Strip any older forms first so upgrades are clean and idempotent.
    cleaned = _strip_indicator_from_format(fmt)
    if DEFAULT_FLAGS_TOKEN in cleaned:
        return cleaned.replace(DEFAULT_FLAGS_TOKEN, MANAGED_FLAGS_TOKEN, 1)
    if "#{window_flags}" in cleaned:
        return cleaned.replace(
            "#{window_flags}",
            "#{?@ai_window_status,#{@ai_window_status},}#{window_flags}",
            1,
        )
    return cleaned + INDICATOR_FORMAT_SNIPPET


def _strip_indicator_from_format(fmt: str) -> str:
    cleaned = fmt.replace(MANAGED_FLAGS_TOKEN, DEFAULT_FLAGS_TOKEN)
    cleaned = cleaned.replace(LEGACY_SPACED_FLAGS_TOKEN, DEFAULT_FLAGS_TOKEN)
    cleaned = cleaned.replace("#{?@ai_window_status, #{@ai_window_status} ,}#{window_flags}", "#{window_flags}")
    cleaned = cleaned.replace("#{?@ai_window_status,#{@ai_window_status},}#{window_flags}", "#{window_flags}")
    cleaned = cleaned.replace(LEGACY_INDICATOR_SNIPPET, "")
    cleaned = cleaned.replace(INDICATOR_FORMAT_SNIPPET, "")
    return cleaned


def is_indicators_enabled(tmux: TmuxClient) -> bool:
    fmt = tmux.get_global_option("window-status-format") or ""
    cur = tmux.get_global_option("window-status-current-format") or ""
    return "@ai_window_status" in fmt and "@ai_window_status" in cur


def enable_window_indicators(tmux: TmuxClient) -> bool:
    """Insert the managed badge snippet before window flags idempotently.

    Produces clean layouts like ``4:提交本次改造 ✓ *`` while preserving idle
    windows identically to native tmux. Also neutralizes tmux's default
    ``window-status-bell-style reverse`` (unless ``@ai-status-bell-style`` is
    ``keep``) and never modifies ``status-right``.
    """
    changed = False
    for opt, prev_opt in PREV_FORMAT_OPTIONS.items():
        current = tmux.get_global_option(opt)
        if current is None:
            current = DEFAULT_WINDOW_FORMAT
        desired = _apply_indicator_to_format(current)
        if desired != current:
            if not tmux.get_global_option(prev_opt):
                tmux.set_global_option(prev_opt, _strip_indicator_from_format(current))
            tmux.set_global_option(opt, desired)
            changed = True

    bell_pref = (tmux.get_global_option("@ai-status-bell-style") or "default").strip().lower()
    if bell_pref != "keep":
        cur_bell_style = tmux.get_global_window_option("window-status-bell-style")
        if cur_bell_style != "default":
            if cur_bell_style and not tmux.get_global_option(PREV_BELL_STYLE_OPTION):
                tmux.set_global_option(PREV_BELL_STYLE_OPTION, cur_bell_style)
            tmux.set_global_window_option("window-status-bell-style", "default")
            changed = True

    silence_bell_pref = (tmux.get_global_option("@ai-status-silence-bell") or "on").strip().lower()
    if silence_bell_pref not in ("off", "0", "false", "no", "keep"):
        if silence_tmux_bell(tmux):
            changed = True
    return changed


def silence_tmux_bell(tmux: TmuxClient) -> bool:
    """Non-destructively set tmux ``bell-action none`` so raw terminal BEL never beeps.

    Saves the previous ``bell-action`` value in ``@ai_prev_bell_action`` so
    ``restore_tmux_bell`` / ``disable_window_indicators`` can cleanly roll back.
    """
    cur_action = tmux.get_global_option("bell-action")
    if cur_action == "none":
        return False
    if cur_action and not tmux.get_global_option(PREV_BELL_ACTION_OPTION):
        tmux.set_global_option(PREV_BELL_ACTION_OPTION, cur_action)
    tmux.set_global_option("bell-action", "none")
    return True


def restore_tmux_bell(tmux: TmuxClient) -> bool:
    """Restore tmux ``bell-action`` to its pre-plugin value if saved."""
    prev_action = tmux.get_global_option(PREV_BELL_ACTION_OPTION)
    if not prev_action:
        return False
    tmux.set_global_option("bell-action", prev_action)
    tmux.run("set-option", "-gu", PREV_BELL_ACTION_OPTION, check=False)
    return True


def is_tmux_bell_silenced(tmux: TmuxClient) -> bool:
    return (tmux.get_global_option("bell-action") or "").strip().lower() == "none"


def disable_window_indicators(tmux: TmuxClient) -> bool:
    """Remove only the managed badge snippet, restore bell style, and clear badges."""
    changed = False
    for opt, prev_opt in PREV_FORMAT_OPTIONS.items():
        prev_val = tmux.get_global_option(prev_opt)
        current = tmux.get_global_option(opt)
        if prev_val:
            tmux.set_global_option(opt, prev_val)
            tmux.run("set-option", "-gu", prev_opt, check=False)
            changed = True
        elif current and "@ai_window_status" in current:
            tmux.set_global_option(opt, _strip_indicator_from_format(current))
            changed = True

    prev_bell = tmux.get_global_option(PREV_BELL_STYLE_OPTION)
    if prev_bell:
        tmux.set_global_window_option("window-status-bell-style", prev_bell)
        tmux.run("set-option", "-gu", PREV_BELL_STYLE_OPTION, check=False)
        changed = True

    if restore_tmux_bell(tmux):
        changed = True

    for _, _, wid, _ in tmux.list_all_windows():
        tmux.unset_window_option(wid, WINDOW_BADGE_OPTION)
    return changed


def is_auto_rename_enabled(tmux: TmuxClient) -> bool:
    opt = (tmux.get_global_option("@ai-status-auto-rename") or "on").strip().lower()
    return opt not in ("off", "0", "false", "no")


def maybe_rename_window(
    tmux: TmuxClient,
    window_id: str,
    current_window_name: str,
    raw_label: Optional[str],
    *,
    max_width: int = 18,
) -> Optional[str]:
    """Rename a generic or plugin-managed tmux window to a short task summary.

    Never overwrites a window name manually customized by the user.
    Returns the new window name if renamed, or None if skipped.
    """
    if not raw_label or not is_auto_rename_enabled(tmux):
        return None
    label = condense_task_label(raw_label, max_width=max_width)
    if not label:
        return None

    prev_auto = tmux.get_window_option(window_id, AUTO_NAME_OPTION)
    is_generic = current_window_name.strip().lower() in GENERIC_WINDOW_NAMES
    is_plugin_owned = bool(prev_auto) and current_window_name == prev_auto
    if not (is_generic or is_plugin_owned):
        return None
    if current_window_name == label:
        return None

    tmux.rename_window(window_id, label)
    tmux.set_window_option(window_id, AUTO_NAME_OPTION, label)
    return label


def refresh_window_badges(
    tmux: TmuxClient,
    records: Iterable[PaneRecord],
    *,
    window_ids: Optional[Iterable[str]] = None,
    ascii_only: bool = False,
    show_background: bool = True,
    show_provider: bool = False,
) -> Dict[str, str]:
    """Recompute and persist ``@ai_window_status`` for affected (or all) windows."""
    by_window: Dict[str, List[PaneRecord]] = {}
    for rec in {r.pane_id: r for r in records}.values():
        by_window.setdefault(rec.window_id, []).append(rec)

    fmt = "#{window_id}\t#{session_id}\t#{@ai_window_status}\t#{window_name}"
    rows = tmux.run("list-windows", "-a", "-F", fmt).stdout
    targets = set(window_ids) if window_ids is not None else None
    updated: Dict[str, str] = {}
    for row in rows.splitlines():
        fields = row.split("\t", 3)
        if len(fields) != 4:
            continue
        wid, sid, previous, wname = fields
        if wid in updated or (targets is not None and wid not in targets):
            continue
        summary = aggregate_window(sid, wid, wname, by_window.get(wid, []))
        badge = render_window_badge(summary, ascii_only=ascii_only, show_background=show_background)
        if show_provider and badge:
            apps = sorted({r.app for r in summary.records if effective_bucket(r) not in ("idle", "done_read")})
            badge = f"[{'+'.join(apps)} {badge[1:]}"
        updated[wid] = badge
        if previous == badge:
            continue
        if badge:
            tmux.set_window_option(wid, WINDOW_BADGE_OPTION, badge)
        else:
            tmux.unset_window_option(wid, WINDOW_BADGE_OPTION)
    return updated
