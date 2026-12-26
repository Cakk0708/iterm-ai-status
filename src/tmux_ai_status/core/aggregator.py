"""Window and Session status aggregation with priority ordering."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Union

from tmux_ai_status.models import (
    PaneRecord,
    STATE_BACKGROUND,
    STATE_CLEARED,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_UNKNOWN,
    STATE_WAITING,
    STATE_WORKING,
)

# Priority order per refactor plan Section 5.5:
# waiting > error > unread done > working/background > read done > idle > unknown
_PRIORITY_KEYS = {
    "waiting": 60,
    "error": 50,
    "done_unread": 40,
    "working": 30,
    "background": 25,
    "done_read": 20,
    "idle": 10,
    "unknown": 5,
    "none": 0,
}


def effective_bucket(record: PaneRecord) -> str:
    if record.state == STATE_WAITING:
        return "waiting"
    if record.state == STATE_ERROR:
        return "error" if record.unread else "idle"
    if record.state == STATE_DONE:
        return "done_unread" if record.unread else "done_read"
    if record.state in (STATE_WORKING, STATE_BACKGROUND):
        return record.state
    if record.state == STATE_IDLE:
        return "idle"
    if record.state == STATE_UNKNOWN:
        return "unknown"
    return "none"


def priority_state_for_records(records: Iterable[PaneRecord]) -> str:
    best_bucket = "none"
    best_score = 0
    for rec in records:
        if rec.state == STATE_CLEARED:
            continue
        bucket = effective_bucket(rec)
        score = _PRIORITY_KEYS.get(bucket, 0)
        if score > best_score:
            best_score = score
            best_bucket = bucket
    if best_bucket in ("done_unread", "done_read"):
        return STATE_DONE
    return best_bucket if best_bucket != "none" else STATE_IDLE


@dataclass
class WindowSummary:
    session_id: str
    window_id: str
    window_name: str
    priority_state: str
    waiting: int = 0
    error: int = 0
    unread_done: int = 0
    working: int = 0
    background: int = 0
    idle: int = 0
    unknown: int = 0
    records: List[PaneRecord] = field(default_factory=list)

    @property
    def total_panes(self) -> int:
        return len(self.records)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "window_id": self.window_id,
            "window_name": self.window_name,
            "priority_state": self.priority_state,
            "counts": {
                "waiting": self.waiting,
                "error": self.error,
                "unread_done": self.unread_done,
                "working": self.working,
                "background": self.background,
                "idle": self.idle,
                "unknown": self.unknown,
                "total": self.total_panes,
            },
            "panes": [r.to_dict() for r in self.records],
        }


@dataclass
class SessionSummary:
    session_id: str
    session_name: str
    priority_state: str
    waiting: int = 0
    error: int = 0
    unread_done: int = 0
    working: int = 0
    background: int = 0
    idle: int = 0
    unknown: int = 0
    windows: List[WindowSummary] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_name": self.session_name,
            "priority_state": self.priority_state,
            "counts": {
                "waiting": self.waiting,
                "error": self.error,
                "unread_done": self.unread_done,
                "working": self.working,
                "background": self.background,
                "idle": self.idle,
                "unknown": self.unknown,
                "windows": len(self.windows),
            },
            "windows": [w.to_dict() for w in self.windows],
        }


def aggregate_window(
    session_id: str,
    window_id: str,
    window_name: str,
    records: Iterable[PaneRecord],
) -> WindowSummary:
    active_recs = [r for r in records if r.state != STATE_CLEARED]
    summary = WindowSummary(
        session_id=session_id,
        window_id=window_id,
        window_name=window_name,
        priority_state=priority_state_for_records(active_recs),
        records=active_recs,
    )
    for rec in active_recs:
        bucket = effective_bucket(rec)
        if bucket == "waiting":
            summary.waiting += 1
        elif bucket == "error":
            summary.error += 1
        elif bucket == "done_unread":
            summary.unread_done += 1
        elif bucket == "working":
            summary.working += 1
        elif bucket == "background":
            summary.background += 1
        elif bucket in ("idle", "done_read"):
            summary.idle += 1
        elif bucket == "unknown":
            summary.unknown += 1
    return summary


def aggregate_sessions(records: Iterable[PaneRecord]) -> List[SessionSummary]:
    by_session: Dict[str, List[PaneRecord]] = {}
    session_names: Dict[str, str] = {}
    for rec in records:
        if rec.state == STATE_CLEARED:
            continue
        by_session.setdefault(rec.session_id, []).append(rec)
        if rec.session_name:
            session_names[rec.session_id] = rec.session_name

    summaries: List[SessionSummary] = []
    for sid in sorted(by_session.keys()):
        sess_records = by_session[sid]
        by_window: Dict[str, List[PaneRecord]] = {}
        window_names: Dict[str, str] = {}
        for rec in sess_records:
            by_window.setdefault(rec.window_id, []).append(rec)
            if rec.window_name:
                window_names[rec.window_id] = rec.window_name

        win_summaries = [
            aggregate_window(sid, wid, window_names.get(wid, ""), by_window[wid])
            for wid in sorted(by_window.keys())
        ]
        sess = SessionSummary(
            session_id=sid,
            session_name=session_names.get(sid, ""),
            priority_state=priority_state_for_records(sess_records),
            waiting=sum(w.waiting for w in win_summaries),
            error=sum(w.error for w in win_summaries),
            unread_done=sum(w.unread_done for w in win_summaries),
            working=sum(w.working for w in win_summaries),
            background=sum(w.background for w in win_summaries),
            idle=sum(w.idle for w in win_summaries),
            unknown=sum(w.unknown for w in win_summaries),
            windows=win_summaries,
        )
        summaries.append(sess)
    return summaries


TITLE_MODES = ("compact", "detailed", "progress", "native")
_FIELDS = ("waiting", "error", "unread_done", "working", "background", "unknown")
_ICONS = ("?", "✗", "✓", "…", "↻", "~")
_ASCII = ("?", "!", "v", "*", "+", "~")
_LABELS = ("等待", "失败", "完成", "运行", "后台", "未知")


def _render_badge(
    summary: Optional[Union[WindowSummary, SessionSummary]],
    *,
    session: bool,
    mode: str,
    ascii_only: bool,
    show_background: bool,
) -> str:
    if summary is None or mode == "native":
        return ""
    counts = {key: getattr(summary, key) for key in _FIELDS}
    if not show_background:
        counts["working"] += counts["background"]
        counts["background"] = 0
    total = sum(counts.values())
    if not total:
        return ""
    icons = _ASCII if ascii_only else (_LABELS if mode == "detailed" else _ICONS)
    parts = []
    for key, icon in zip(_FIELDS, icons):
        count = counts[key]
        if not count:
            continue
        if mode == "progress" and key == "unread_done":
            continue
        numbered = count > 1 or (session and (total > 1 or mode == "detailed"))
        parts.append(f"{icon}{count}" if numbered else icon)
    if mode == "progress":
        parts.insert(0, f"{summary.unread_done}/{total}")
    separator = " " if session else ""
    return f"[{separator.join(parts)}]"


def render_window_badge(
    summary: Optional[WindowSummary], *, ascii_only: bool = False, show_background: bool = True
) -> str:
    return _render_badge(summary, session=False, mode="compact",
                         ascii_only=ascii_only, show_background=show_background)


def render_session_badge(
    summary: Optional[SessionSummary], *, mode: str = "compact",
    ascii_only: bool = False, show_background: bool = True
) -> str:
    """Count only visible tasks. Progress is unread completions / visible tasks."""
    return _render_badge(summary, session=True, mode=mode,
                         ascii_only=ascii_only, show_background=show_background)
