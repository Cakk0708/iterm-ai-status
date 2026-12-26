"""Opt-in tmux terminal titles and pane borders. Leave custom local formats intact."""
from __future__ import annotations

from typing import Iterable

from tmux_ai_status.core.aggregator import (
    aggregate_sessions, aggregate_window, render_session_badge, render_window_badge,
)
from tmux_ai_status.models import PaneRecord
from tmux_ai_status.tmux.client import TmuxClient

SESSION_OPTION = "@ai_session_status"
PANE_OPTION = "@ai_pane_status"
SESSION_SNIPPET = "#{?@ai_session_status, #{@ai_session_status},}"
PANE_SNIPPET = "#{?@ai_pane_status,#{@ai_pane_status} ,}"


def _format(tmux: TmuxClient, option: str, scope: str) -> str:
    # Whitespace and empty user formats must round-trip exactly.
    return tmux.run("show-options", scope + "v", option).stdout.rstrip("\r\n")


def configure_titles(tmux: TmuxClient, enabled: bool, *, panes: bool = False) -> None:
    """Insert only our own snippet, preserving later user edits on removal."""
    if panes:
        scope, fmt, toggle = "-gw", "pane-border-format", "pane-border-status"
        snippet, active = PANE_SNIPPET, "top"
        marker = "@ai_enabled_pane_border"
    else:
        scope, fmt, toggle = "-g", "set-titles-string", "set-titles"
        snippet, active = SESSION_SNIPPET, "on"
        marker = "@ai_enabled_set_titles"
    current = _format(tmux, fmt, scope)
    status = _format(tmux, toggle, scope)
    if enabled:
        if snippet not in current:
            if panes:
                desired = snippet + current
            elif current.startswith("#S"):
                desired = "#S" + snippet + current[2:]
            elif current.startswith("#{session_name}"):
                desired = current.replace("#{session_name}", "#{session_name}" + snippet, 1)
            else:
                desired = current + snippet
            tmux.run("set-option", scope, fmt, desired)
        if status == "off":
            tmux.set_global_option(marker, "1")
            tmux.run("set-option", scope, toggle, active)
        return

    if snippet in current:
        tmux.run("set-option", scope, fmt, current.replace(snippet, "", 1))
    if tmux.get_global_option(marker):
        if status == active and snippet in current:
            tmux.run("set-option", scope, toggle, "off")
        tmux.run("set-option", "-gu", marker)
    cmd, flag, key, option = (
        ("list-panes", "-pu", "pane_id", PANE_OPTION) if panes else
        ("list-sessions", "-u", "session_id", SESSION_OPTION)
    )
    args = ["-a"] if panes else []
    targets = tmux.run(cmd, *args, "-F", f"#{{?{option},#{{{key}}},}}").stdout.split()
    for target in set(targets):
        tmux.run("set-option", flag, "-t", target, option, check=False)


def refresh_titles(
    tmux: TmuxClient, records: Iterable[PaneRecord], *, ascii_only: bool, show_background: bool
) -> None:
    """Compare cached values before writing, including sessions with no remaining tasks."""
    records = list(records)
    summaries = {s.session_id: s for s in aggregate_sessions(records)}
    fmt = ("#{session_id}\t#{@ai_session_status}\t#{@ai-status-title-mode}\t"
           "#{set-titles-string}")
    for line in tmux.run("list-sessions", "-F", fmt).stdout.splitlines():
        fields = line.split("\t", 3)
        if len(fields) != 4 or SESSION_OPTION not in fields[3]:
            continue
        sid, old, mode, _ = fields
        badge = render_session_badge(summaries.get(sid), mode=mode or "compact",
                                     ascii_only=ascii_only, show_background=show_background)
        if old != badge:
            if badge:
                tmux.run("set-option", "-t", sid, SESSION_OPTION, badge)
            else:
                tmux.run("set-option", "-u", "-t", sid, SESSION_OPTION)

    if PANE_OPTION not in _format(tmux, "pane-border-format", "-gw"):
        return
    by_pane = {r.pane_id: r for r in records}
    rows = tmux.run("list-panes", "-a", "-F", "#{pane_id}\t#{@ai_pane_status}").stdout
    for line in set(rows.splitlines()):
        pid, _, old = line.partition("\t")
        rec = by_pane.get(pid)
        label = ""
        if rec:
            summary = aggregate_window(rec.session_id, rec.window_id, rec.window_name, [rec])
            badge = render_window_badge(summary, ascii_only=ascii_only, show_background=show_background)
            if badge:
                label = f"{rec.app} {badge}"
        if label != old:
            if label:
                tmux.set_pane_option(pid, PANE_OPTION, label)
            else:
                tmux.unset_pane_option(pid, PANE_OPTION)
