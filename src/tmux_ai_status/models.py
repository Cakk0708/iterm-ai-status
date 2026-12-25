"""Core domain models for tmux-ai-status."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1

STATE_IDLE = "idle"
STATE_WORKING = "working"
STATE_WAITING = "waiting"
STATE_BACKGROUND = "background"
STATE_DONE = "done"
STATE_ERROR = "error"
STATE_UNKNOWN = "unknown"
STATE_CLEARED = "cleared"

VALID_STATES = frozenset({
    STATE_IDLE,
    STATE_WORKING,
    STATE_WAITING,
    STATE_BACKGROUND,
    STATE_DONE,
    STATE_ERROR,
    STATE_UNKNOWN,
    STATE_CLEARED,
})

ACTIVE_RUN_STATES = frozenset({
    STATE_WORKING,
    STATE_WAITING,
    STATE_BACKGROUND,
})

UNREAD_STATES = frozenset({
    STATE_DONE,
    STATE_ERROR,
    STATE_WAITING,
})


@dataclass(frozen=True)
class PaneContext:
    """Verified tmux pane topology snapshot from a specific tmux server."""

    socket_path: str
    server_instance: str
    session_id: str
    session_name: str
    window_id: str
    window_name: str
    window_active: bool
    pane_id: str
    pane_tty: str


@dataclass(frozen=True)
class ClientInfo:
    """Metadata of a tmux client attached to a session."""

    tty: str
    session_id: str
    session_name: str
    control_mode: bool
    termname: str = ""
    termtype: str = ""
    flags: str = ""


@dataclass(frozen=True)
class StatusEvent:
    """Provider-agnostic normalized lifecycle event (never stores prompts or transcripts)."""

    provider: str
    app: str
    state: str
    event_name: str
    reason: Optional[str] = None
    run_id: Optional[str] = None
    fully_idle: Optional[bool] = None
    task_label: Optional[str] = None
    summary_context: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if self.state not in VALID_STATES:
            raise ValueError(f"invalid internal state: {self.state}")


@dataclass
class PaneRecord:
    """Persisted runtime state record stored on a tmux pane."""

    schema_version: int
    server_instance: str
    session_id: str
    window_id: str
    pane_id: str
    provider: str
    app: str
    run_id: str
    state: str
    sequence: int
    updated_at: str
    unread: bool = False
    reason: Optional[str] = None
    session_name: str = ""
    window_name: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["PaneRecord"]:
        if not isinstance(data, dict):
            return None
        try:
            if int(data.get("schema_version", 0)) != SCHEMA_VERSION:
                return None
            state = str(data["state"])
            if state not in VALID_STATES:
                return None
            return cls(
                schema_version=SCHEMA_VERSION,
                server_instance=str(data["server_instance"]),
                session_id=str(data["session_id"]),
                window_id=str(data["window_id"]),
                pane_id=str(data["pane_id"]),
                provider=str(data["provider"]),
                app=str(data.get("app") or data["provider"]),
                run_id=str(data["run_id"]),
                state=state,
                sequence=int(data["sequence"]),
                updated_at=str(data["updated_at"]),
                unread=bool(data.get("unread", False)),
                reason=None if data.get("reason") is None else str(data["reason"]),
                session_name=str(data.get("session_name", "")),
                window_name=str(data.get("window_name", "")),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class DeliveryAttempt:
    """Outcome of attempting to deliver an OSC 7501 update to one target TTY."""

    target: str
    route: str
    status: str  # "sent" | "skipped" | "failed"
    detail: str = ""


@dataclass
class DeliveryReport:
    """Full diagnostic report separating storage, change detection, routing, and transport."""

    stored: bool
    changed: bool
    route_mode: str
    task_id: str = ""
    targets_found: int = 0
    delivered: List[DeliveryAttempt] = field(default_factory=list)
    skipped: List[DeliveryAttempt] = field(default_factory=list)
    failed: List[DeliveryAttempt] = field(default_factory=list)
    store_error: Optional[str] = None

    @property
    def sent_count(self) -> int:
        return len(self.delivered)

    def summary(self) -> str:
        parts = [
            f"stored={'ok' if self.stored else 'err'}",
            f"changed={'yes' if self.changed else 'no'}",
            f"route={self.route_mode}",
            f"targets={self.targets_found}",
            f"sent={len(self.delivered)}",
        ]
        if self.skipped:
            reasons = ",".join(sorted({a.detail or "skip" for a in self.skipped}))
            parts.append(f"skipped={len(self.skipped)}({reasons})")
        if self.failed:
            errs = ",".join(sorted({a.detail or "err" for a in self.failed}))
            parts.append(f"failed={len(self.failed)}({errs})")
        if self.store_error:
            parts.append(f"store_err={self.store_error}")
        return " ".join(parts)
