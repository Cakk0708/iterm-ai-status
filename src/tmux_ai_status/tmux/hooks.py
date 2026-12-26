"""Managed tmux 3.6a lifecycle hook registration with isolated hook indices.

Follows ADR-0001 verified constraints:
- Uses dedicated index [98] so existing user [0] hooks are never overwritten.
- Uses ``run-shell -b`` so hooks never block tmux UI responsiveness.
- Uses ``#{q:...}`` escaping and avoids double-quoted ``#{session_id}`` (which would
  expand ``$0``/``$1`` in POSIX sh).
"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Dict, List, Optional

from tmux_ai_status.tmux.client import TmuxClient

HOOK_INDEX = 98
MANAGED_HOOK_EVENTS = (
    "client-attached",
    "client-session-changed",
    "pane-exited",
    "pane-died",
    "after-kill-pane",
    "window-linked",
    "window-unlinked",
    "window-layout-changed",
)
WINDOW_SCOPED_HOOKS = frozenset({"pane-exited", "pane-died", "window-layout-changed"})


def _default_src_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def build_hook_command(
    event_name: str,
    *,
    python_bin: Optional[str] = None,
    src_dir: Optional[Path] = None,
    extra_args: Optional[List[str]] = None,
) -> str:
    py = shlex.quote(python_bin or sys.executable)
    src = shlex.quote(str(src_dir or _default_src_dir()))
    parts = [
        f"PYTHONPATH={src}",
        py,
        "-m",
        "tmux_ai_status.cli",
        "_tmux-event",
        "--event",
        shlex.quote(event_name),
        "--socket",
        "#{q:socket_path}",
    ]
    if event_name in ("client-attached", "client-session-changed"):
        parts.extend(["--client", "#{q:hook_client}"])
    elif event_name in ("pane-exited", "pane-died"):
        parts.extend(["--pane", "#{q:hook_pane}"])
    if extra_args:
        parts.extend(shlex.quote(a) for a in extra_args)
    shell_cmd = " ".join(parts)
    # Single-quote the entire command passed to tmux run-shell -b; inside tmux format
    # expansion happens before sh executes the command, and #{q:...} safely quotes values.
    return f"run-shell -b '{shell_cmd}'"


def indexed_hook_name(event_name: str, index: int = HOOK_INDEX) -> str:
    return f"{event_name}[{index}]"


def install_hooks(
    tmux: TmuxClient,
    *,
    python_bin: Optional[str] = None,
    src_dir: Optional[Path] = None,
    extra_args: Optional[List[str]] = None,
    index: int = HOOK_INDEX,
) -> Dict[str, str]:
    installed: Dict[str, str] = {}
    for event_name in MANAGED_HOOK_EVENTS:
        name = indexed_hook_name(event_name, index=index)
        cmd = build_hook_command(
            event_name,
            python_bin=python_bin,
            src_dir=src_dir,
            extra_args=extra_args,
        )
        tmux.set_global_hook(name, cmd, window_scope=(event_name in WINDOW_SCOPED_HOOKS))
        installed[name] = cmd
    return installed


def uninstall_hooks(tmux: TmuxClient, *, index: int = HOOK_INDEX) -> List[str]:
    removed: List[str] = []
    for event_name in MANAGED_HOOK_EVENTS:
        name = indexed_hook_name(event_name, index=index)
        tmux.unset_global_hook(name, window_scope=(event_name in WINDOW_SCOPED_HOOKS))
        removed.append(name)
    return removed


def list_installed_hooks(tmux: TmuxClient, *, index: int = HOOK_INDEX) -> List[str]:
    prefixes = tuple(indexed_hook_name(ev, index=index) for ev in MANAGED_HOOK_EVENTS)
    return [line for line in tmux.list_global_hooks() if line.startswith(prefixes)]
