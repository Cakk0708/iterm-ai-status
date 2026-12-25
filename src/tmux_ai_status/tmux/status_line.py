"""Non-destructive tmux window status indicator integration.

Stores pre-rendered badges in the window user option ``@ai_window_status`` so tmux
renders them with zero polling overhead. Never touches ``status-right`` (preserving
tmux-continuum and any user-configured status-right components).
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

from tmux_ai_status.core.aggregator import aggregate_window, render_window_badge
from tmux_ai_status.models import PaneRecord
from tmux_ai_status.tmux.client import TmuxClient

WINDOW_BADGE_OPTION = "@ai_window_status"
INDICATOR_FORMAT_SNIPPET = "#{?@ai_window_status, #{@ai_window_status},}"
DEFAULT_WINDOW_FORMAT = "#I:#W#{?window_flags,#{window_flags}, }"


def is_indicators_enabled(tmux: TmuxClient) -> bool:
    fmt = tmux.get_global_option("window-status-format") or ""
    cur = tmux.get_global_option("window-status-current-format") or ""
    return INDICATOR_FORMAT_SNIPPET in fmt and INDICATOR_FORMAT_SNIPPET in cur


def enable_window_indicators(tmux: TmuxClient) -> bool:
    """Append the managed badge snippet to window-status formats idempotently.

    Preserves existing window name, index, flags, styles, and never modifies status-right.
    """
    changed = False
    for opt in ("window-status-format", "window-status-current-format"):
        current = tmux.get_global_option(opt)
        if current is None:
            current = DEFAULT_WINDOW_FORMAT
        if INDICATOR_FORMAT_SNIPPET not in current:
            tmux.set_global_option(opt, current + INDICATOR_FORMAT_SNIPPET)
            changed = True
    return changed


def disable_window_indicators(tmux: TmuxClient) -> bool:
    """Remove only the managed badge snippet from window-status formats and clear badges."""
    changed = False
    for opt in ("window-status-format", "window-status-current-format"):
        current = tmux.get_global_option(opt)
        if current and INDICATOR_FORMAT_SNIPPET in current:
            tmux.set_global_option(opt, current.replace(INDICATOR_FORMAT_SNIPPET, ""))
            changed = True
    for _, _, wid, _ in tmux.list_all_windows():
        tmux.unset_window_option(wid, WINDOW_BADGE_OPTION)
    return changed


def refresh_window_badges(
    tmux: TmuxClient,
    records: Iterable[PaneRecord],
    *,
    window_ids: Optional[Iterable[str]] = None,
    ascii_only: bool = False,
) -> Dict[str, str]:
    """Recompute and persist ``@ai_window_status`` for affected (or all) windows."""
    by_window: Dict[str, List[PaneRecord]] = {}
    for rec in records:
        by_window.setdefault(rec.window_id, []).append(rec)

    all_windows = tmux.list_all_windows()
    win_meta: Dict[str, tuple[str, str]] = {}
    for sid, _, wid, wname in all_windows:
        win_meta.setdefault(wid, (sid, wname))

    target_wids = list(win_meta.keys()) if window_ids is None else list(dict.fromkeys(window_ids))
    updated: Dict[str, str] = {}
    for wid in target_wids:
        if wid not in win_meta:
            continue
        sid, wname = win_meta[wid]
        summary = aggregate_window(sid, wid, wname, by_window.get(wid, []))
        badge = render_window_badge(summary, ascii_only=ascii_only)
        if badge:
            tmux.set_window_option(wid, WINDOW_BADGE_OPTION, badge)
        else:
            tmux.unset_window_option(wid, WINDOW_BADGE_OPTION)
        updated[wid] = badge
    return updated
