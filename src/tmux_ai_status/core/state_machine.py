"""Pure state machine for pane-level AI task lifecycle transitions."""
from __future__ import annotations

import datetime
import uuid
from typing import Callable, Optional, Tuple

from tmux_ai_status.models import (
    ACTIVE_RUN_STATES,
    PaneContext,
    PaneRecord,
    SCHEMA_VERSION,
    STATE_CLEARED,
    STATE_IDLE,
    STATE_WORKING,
    StatusEvent,
    UNREAD_STATES,
)


def _default_now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _default_run_id() -> str:
    return "run-" + uuid.uuid4().hex[:12]


def _should_start_new_run(current: Optional[PaneRecord], event: StatusEvent) -> bool:
    if current is None:
        return True
    if current.provider != event.provider:
        return True
    if event.run_id and event.run_id != current.run_id:
        return True
    # Starting work after a terminal/idle state begins a fresh run.
    if event.state == STATE_WORKING and current.state not in ACTIVE_RUN_STATES:
        return True
    # SessionStart / fresh idle after cleared starts a new run id.
    if event.state == STATE_IDLE and current.state == STATE_CLEARED:
        return True
    return False


def apply_event(
    current: Optional[PaneRecord],
    event: StatusEvent,
    ctx: PaneContext,
    *,
    now_fn: Callable[[], str] = _default_now,
    run_id_fn: Callable[[], str] = _default_run_id,
) -> Tuple[PaneRecord, bool]:
    """Apply a normalized StatusEvent to the current PaneRecord.

    Returns ``(new_record, should_emit)`` where ``should_emit`` is False when
    the event represents a redundant no-op (e.g., repeated PreInvocation while
    already working in the same run, or duplicate Stop with identical state).
    """
    # Discard stale record belonging to a different tmux server instance.
    if current is not None and current.server_instance != ctx.server_instance:
        current = None

    # If the provider supplied a run_id that differs from the current active run,
    # check if it's a duplicate/stale event? Provider run_ids are treated as authoritative
    # when new; if the same run_id repeats the exact same state, deduplicate.
    if _should_start_new_run(current, event):
        run_id = event.run_id or run_id_fn()
    else:
        assert current is not None
        run_id = event.run_id or current.run_id

    same_run = current is not None and current.run_id == run_id and current.provider == event.provider
    same_state = same_run and current.state == event.state
    same_reason = same_state and current.reason == event.reason
    same_location = (
        current is not None
        and current.session_id == ctx.session_id
        and current.window_id == ctx.window_id
        and current.session_name == ctx.session_name
        and current.window_name == ctx.window_name
    )

    if same_state and same_reason and same_location:
        # Redundant duplicate (e.g., repeated PreInvocation in the same active turn,
        # or duplicate Stop with the same outcome): keep sequence/record stable and skip emit.
        return current, False

    next_seq = 1 if current is None else current.sequence + 1
    unread = event.state in UNREAD_STATES

    record = PaneRecord(
        schema_version=SCHEMA_VERSION,
        server_instance=ctx.server_instance,
        session_id=ctx.session_id,
        window_id=ctx.window_id,
        pane_id=ctx.pane_id,
        provider=event.provider,
        app=event.app,
        run_id=run_id,
        state=event.state,
        sequence=next_seq,
        updated_at=now_fn(),
        unread=unread,
        reason=event.reason,
        session_name=ctx.session_name,
        window_name=ctx.window_name,
    )

    # Emit whenever state changed, run changed, or pane moved across sessions/windows.
    should_emit = (not same_state) or (not same_run) or (
        current is not None
        and (current.session_id != ctx.session_id or current.window_id != ctx.window_id)
    )
    return record, should_emit
