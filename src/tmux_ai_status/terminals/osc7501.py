"""OSC 7501 (Program Status Protocol) encoding with task IDs, titles, and safe clear."""
from __future__ import annotations

import base64
import re
from typing import Optional

from tmux_ai_status.models import (
    STATE_BACKGROUND,
    STATE_CLEARED,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_UNKNOWN,
    STATE_WAITING,
    STATE_WORKING,
)

NAMESPACE_ROOT = "tmux-ai-status"

OSC_STATES = frozenset({"idle", "working", "blocked", "done", "error", "clear"})

INTERNAL_TO_OSC = {
    STATE_IDLE: "idle",
    STATE_WORKING: "working",
    STATE_WAITING: "blocked",
    STATE_BACKGROUND: "working",  # v1 compatible mapping per refactor plan 3.2
    STATE_DONE: "done",
    STATE_ERROR: "error",
    STATE_UNKNOWN: "clear",
    STATE_CLEARED: "clear",
}

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,32}$")
_APP_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,32}$")
_PANE_RE = re.compile(r"^%([0-9]+)$")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.+-]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def osc_state_for_internal(internal_state: str) -> str:
    if internal_state in INTERNAL_TO_OSC:
        return INTERNAL_TO_OSC[internal_state]
    if internal_state in OSC_STATES:
        return internal_state
    raise ValueError(f"unsupported state: {internal_state}")


def validate_task_id(task_id: str) -> str:
    """Validate an OSC 7501 task id (1..8 segments of 1..32 safe ASCII chars, <=128 bytes)."""
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    if len(task_id.encode("ascii", errors="strict")) > 128:
        raise ValueError("task_id exceeds 128 bytes")
    segments = task_id.split("/")
    if not (1 <= len(segments) <= 8):
        raise ValueError("task_id must have 1 to 8 segments")
    for seg in segments:
        if not _SEGMENT_RE.fullmatch(seg):
            raise ValueError(f"invalid task_id segment: {seg!r}")
    return task_id


def sanitize_server_segment(server_instance: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("-", str(server_instance)).strip("-")
    if not cleaned:
        cleaned = "default"
    return ("s" + cleaned)[:32]


def namespace_id_for_server(server_instance: str) -> str:
    seg = sanitize_server_segment(server_instance)
    return validate_task_id(f"{NAMESPACE_ROOT}/{seg}")


def task_id_for_pane(server_instance: str, pane_id: str) -> str:
    match = _PANE_RE.fullmatch(pane_id)
    if not match:
        raise ValueError(f"invalid tmux pane_id: {pane_id!r}")
    prefix = namespace_id_for_server(server_instance)
    return validate_task_id(f"{prefix}/pane-{match.group(1)}")


def encode_title(title: str, max_bytes: int = 192) -> str:
    """Sanitize and Base64-encode a UTF-8 title (<= max_bytes decoded)."""
    cleaned = _CTRL_RE.sub(" ", str(title)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return ""
    raw = cleaned.encode("utf-8")
    if len(raw) > max_bytes:
        # Truncate cleanly on UTF-8 codepoint boundary.
        raw = raw[:max_bytes]
        while raw:
            try:
                raw.decode("utf-8")
                break
            except UnicodeDecodeError:
                raw = raw[:-1]
    return base64.b64encode(raw).decode("ascii")


def build_osc7501_payload(
    state: str,
    *,
    task_id: Optional[str] = None,
    app: Optional[str] = None,
    title: Optional[str] = None,
    msg: Optional[str] = None,
) -> str:
    osc_state = osc_state_for_internal(state)
    if osc_state not in OSC_STATES:
        raise ValueError(f"invalid OSC state: {osc_state}")

    fields = []
    if task_id is not None:
        fields.append("id=" + validate_task_id(task_id))
    fields.append("state=" + osc_state)
    if app is not None:
        if not _APP_RE.fullmatch(app):
            raise ValueError(f"invalid app token: {app!r}")
        fields.append("app=" + app)
    if title:
        encoded = encode_title(title, max_bytes=192)
        if encoded:
            fields.append("title=" + encoded)
    if msg:
        encoded_msg = encode_title(msg, max_bytes=192)
        if encoded_msg:
            fields.append("msg=" + encoded_msg)
    return ":".join(fields)


def encode_raw_osc7501(
    state: str,
    *,
    task_id: Optional[str] = None,
    app: Optional[str] = None,
    title: Optional[str] = None,
    msg: Optional[str] = None,
) -> bytes:
    """Encode a native OSC 7501 escape sequence for direct outer terminal (client TTY) delivery."""
    payload = build_osc7501_payload(state, task_id=task_id, app=app, title=title, msg=msg)
    return b"\x1b]7501;" + payload.encode("ascii") + b"\x07"


def encode_dcs_osc7501(
    state: str,
    *,
    task_id: Optional[str] = None,
    app: Optional[str] = None,
    title: Optional[str] = None,
    msg: Optional[str] = None,
) -> bytes:
    """Encode a tmux DCS passthrough wrapped OSC 7501 sequence for pane TTY delivery."""
    payload = build_osc7501_payload(state, task_id=task_id, app=app, title=title, msg=msg)
    return b"\x1bPtmux;\x1b\x1b]7501;" + payload.encode("ascii") + b"\x07\x1b\\"


def encode_clear(task_id: str, *, dcs: bool = False) -> bytes:
    """Encode an explicit scoped clear packet. Never emits a bare global clear without an ID."""
    validated = validate_task_id(task_id)
    if dcs:
        return encode_dcs_osc7501("clear", task_id=validated)
    return encode_raw_osc7501("clear", task_id=validated)
