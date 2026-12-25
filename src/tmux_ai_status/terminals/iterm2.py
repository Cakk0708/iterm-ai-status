"""iTerm2 local TTY validation, bounded non-blocking writer, and client eligibility checks."""
from __future__ import annotations

import os
import re
import stat
import time
from typing import Tuple

from tmux_ai_status.models import ClientInfo

TTY_PATH_RE = re.compile(r"^/dev/(ttys[0-9A-Za-z]+|pts/[0-9]+)$")


class TerminalTransportError(RuntimeError):
    """Raised when a target TTY fails safety validation or bounded write delivery."""


def validate_local_tty(tty_path: str) -> None:
    """Verify ``tty_path`` is a local character device owned by the current user."""
    if not isinstance(tty_path, str) or not TTY_PATH_RE.fullmatch(tty_path):
        raise TerminalTransportError("invalid_tty_path")
    try:
        info = os.stat(tty_path)
    except OSError as exc:
        raise TerminalTransportError("tty_stat_failed") from exc
    if not stat.S_ISCHR(info.st_mode) or info.st_uid != os.getuid():
        raise TerminalTransportError("tty_not_owned_char_device")


def write_tty(tty_path: str, packet: bytes, timeout: float = 0.5) -> int:
    """Write ``packet`` to a validated local TTY with bounded EAGAIN/short-write retries.

    Per Phase 0 verification (ADR-0001), busy outer tmux client TTYs on macOS can
    intermittently return EAGAIN (Errno 35) under O_NONBLOCK. We retry briefly up
    to ``timeout`` seconds without ever blocking indefinitely.
    """
    validate_local_tty(tty_path)
    try:
        fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as exc:
        raise TerminalTransportError("tty_open_failed") from exc
    try:
        view = memoryview(packet)
        total = len(packet)
        sent = 0
        deadline = time.monotonic() + max(0.05, timeout)
        while sent < total:
            try:
                written = os.write(fd, view[sent:])
                if written <= 0:
                    raise TerminalTransportError("tty_zero_write")
                sent += written
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TerminalTransportError("tty_write_timeout") from exc
                time.sleep(0.02)
            except OSError as exc:
                raise TerminalTransportError("tty_write_error") from exc
        return sent
    finally:
        os.close(fd)


def is_supported_direct_client(
    client: ClientInfo,
    *,
    allow_unknown_termtype: bool = False,
) -> Tuple[bool, str]:
    """Decide whether a tmux client is safe for Route B direct raw OSC 7501 writes."""
    if client.control_mode:
        return False, "control_mode"

    termtype_lower = (client.termtype or "").lower()
    termname_lower = (client.termname or "").lower()

    # Explicitly reject nested tmux / GNU screen clients.
    if termtype_lower.startswith(("tmux", "screen")):
        return False, "nested_multiplexer"
    if not termtype_lower and termname_lower.startswith(("tmux", "screen")):
        return False, "nested_multiplexer"

    # Accept verified iTerm2 clients.
    if termtype_lower.startswith("iterm2"):
        return True, "iterm2"

    if allow_unknown_termtype and client.tty:
        return True, "generic_tty"

    return False, "unsupported_termtype"
