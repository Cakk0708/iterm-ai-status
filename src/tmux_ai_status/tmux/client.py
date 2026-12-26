"""Safe tmux CLI client bound to a specific server socket."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import List, Mapping, Optional, Tuple

from tmux_ai_status.models import ClientInfo, PaneContext

PROVIDER_SESSION_OPTION = "@ai_provider_session_id"


@dataclass(frozen=True)
class PaneRuntimeInfo:
    """Lightweight live pane metadata used for daemon-hosted provider pane resolution."""

    pane_id: str
    session_id: str
    window_id: str
    window_active: bool
    pane_active: bool
    current_command: str
    current_path: str
    provider_session_id: str = ""

PANE_ID_RE = re.compile(r"^%[0-9]+$")
WINDOW_ID_RE = re.compile(r"^@[0-9]+$")
SESSION_ID_RE = re.compile(r"^\$[0-9]+$")


class TmuxError(RuntimeError):
    """Raised when tmux cannot be invoked or returns invalid topology data."""


def parse_tmux_env(env: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """Extract and validate ``(socket_path, pane_id)`` from ``TMUX`` and ``TMUX_PANE``."""
    source = os.environ if env is None else env
    pane = source.get("TMUX_PANE", "")
    tmux_env = source.get("TMUX", "")
    if not PANE_ID_RE.fullmatch(pane) or not tmux_env:
        raise TmuxError("missing or invalid TMUX/TMUX_PANE environment")
    socket = tmux_env.rsplit(",", 2)[0]
    if not socket.startswith("/"):
        raise TmuxError("invalid tmux socket path")
    return socket, pane


_FALLBACK_TMUX_PATHS = (
    "/opt/homebrew/bin/tmux",
    "/usr/local/bin/tmux",
    "/usr/bin/tmux",
    "/bin/tmux",
)


def _find_tmux_binary() -> Optional[str]:
    found = shutil.which("tmux")
    if found:
        return found
    for candidate in _FALLBACK_TMUX_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class TmuxClient:
    """Thin, explicit wrapper around a specific tmux server socket."""

    def __init__(self, socket_path: str, tmux_bin: Optional[str] = None, timeout: float = 2.0):
        if not socket_path or not socket_path.startswith("/"):
            raise TmuxError("invalid tmux socket path")
        self.socket_path = socket_path
        self.tmux_bin = tmux_bin or _find_tmux_binary()
        if not self.tmux_bin:
            raise TmuxError("tmux binary not found on PATH")
        self.timeout = timeout

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> Tuple["TmuxClient", str]:
        socket_path, pane_id = parse_tmux_env(env)
        return cls(socket_path), pane_id

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        # Hook processes may inherit a minimal locale. Preserve Unicode when
        # reading back window names, cached badges and user-supplied formats.
        cmd = [self.tmux_bin, "-u", "-S", self.socket_path, *args]
        try:
            return subprocess.run(
                cmd,
                check=check,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise TmuxError(f"tmux command timed out: {args[0] if args else ''}") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise TmuxError(f"tmux command failed ({exc.returncode}): {detail or args[0]}") from exc
        except OSError as exc:
            raise TmuxError(f"failed to execute tmux: {exc}") from exc

    def get_pane_context(self, pane_id: str) -> PaneContext:
        if not PANE_ID_RE.fullmatch(pane_id):
            raise TmuxError(f"invalid pane_id: {pane_id!r}")
        fmt = "\t".join([
            "#{pane_id}",
            "#{pane_tty}",
            "#{window_id}",
            "#{window_name}",
            "#{window_active}",
            "#{session_id}",
            "#{session_name}",
            "#{pid}",
            "#{start_time}",
        ])
        out = self.run("display-message", "-p", "-t", pane_id, fmt).stdout.rstrip("\r\n")
        fields = out.split("\t")
        if len(fields) != 9 or fields[0] != pane_id:
            raise TmuxError(f"failed to resolve pane context for {pane_id}")
        p_id, p_tty, w_id, w_name, w_active, s_id, s_name, srv_pid, srv_start = fields
        if not WINDOW_ID_RE.fullmatch(w_id) or not SESSION_ID_RE.fullmatch(s_id):
            raise TmuxError(f"unexpected window/session ids for {pane_id}")
        return PaneContext(
            socket_path=self.socket_path,
            server_instance=f"{srv_pid}-{srv_start}",
            session_id=s_id,
            session_name=s_name,
            window_id=w_id,
            window_name=w_name,
            window_active=(w_active == "1"),
            pane_id=p_id,
            pane_tty=p_tty,
        )

    def get_server_instance(self) -> str:
        out = self.run("display-message", "-p", "#{pid}-#{start_time}").stdout.strip()
        if not out or "-" not in out:
            raise TmuxError("failed to resolve tmux server instance")
        return out

    def list_sessions_for_window(self, window_id: str) -> List[str]:
        if not WINDOW_ID_RE.fullmatch(window_id):
            raise TmuxError(f"invalid window_id: {window_id!r}")
        out = self.run("list-windows", "-a", "-F", "#{window_id}\t#{session_id}").stdout
        sessions = []
        seen = set()
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0] == window_id and SESSION_ID_RE.fullmatch(parts[1]):
                if parts[1] not in seen:
                    seen.add(parts[1])
                    sessions.append(parts[1])
        return sessions

    def list_clients_for_session(self, session_id: str) -> List[ClientInfo]:
        if not SESSION_ID_RE.fullmatch(session_id):
            raise TmuxError(f"invalid session_id: {session_id!r}")
        fmt = "\t".join([
            "#{client_tty}",
            "#{session_id}",
            "#{client_session}",
            "#{client_control_mode}",
            "#{client_termname}",
            "#{client_termtype}",
            "#{client_flags}",
        ])
        out = self.run("list-clients", "-t", session_id, "-F", fmt).stdout
        clients: List[ClientInfo] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                continue
            tty, s_id, s_name, cmode, termname, termtype, flags = parts
            clients.append(ClientInfo(
                tty=tty,
                session_id=s_id,
                session_name=s_name,
                control_mode=(cmode != "0"),
                termname=termname,
                termtype=termtype,
                flags=flags,
            ))
        return clients

    def list_all_panes(self, session_filter: Optional[str] = None) -> List[PaneContext]:
        fmt = "\t".join([
            "#{pane_id}",
            "#{pane_tty}",
            "#{window_id}",
            "#{window_name}",
            "#{window_active}",
            "#{session_id}",
            "#{session_name}",
            "#{pid}",
            "#{start_time}",
        ])
        args = ["list-panes", "-a", "-F", fmt]
        if session_filter:
            args = ["list-panes", "-s", "-t", session_filter, "-F", fmt]
        out = self.run(*args).stdout
        contexts: List[PaneContext] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 9:
                continue
            p_id, p_tty, w_id, w_name, w_active, s_id, s_name, srv_pid, srv_start = parts
            contexts.append(PaneContext(
                socket_path=self.socket_path,
                server_instance=f"{srv_pid}-{srv_start}",
                session_id=s_id,
                session_name=s_name,
                window_id=w_id,
                window_name=w_name,
                window_active=(w_active == "1"),
                pane_id=p_id,
                pane_tty=p_tty,
            ))
        return contexts

    def get_pane_option(self, pane_id: str, option: str) -> Optional[str]:
        if not PANE_ID_RE.fullmatch(pane_id):
            raise TmuxError(f"invalid pane_id: {pane_id!r}")
        res = self.run("show-options", "-pv", "-t", pane_id, option, check=False)
        if res.returncode != 0:
            return None
        val = res.stdout.rstrip("\r\n")
        return val if val else None

    def set_pane_option(self, pane_id: str, option: str, value: str) -> None:
        if not PANE_ID_RE.fullmatch(pane_id):
            raise TmuxError(f"invalid pane_id: {pane_id!r}")
        self.run("set-option", "-p", "-t", pane_id, option, value)

    def unset_pane_option(self, pane_id: str, option: str) -> None:
        if not PANE_ID_RE.fullmatch(pane_id):
            raise TmuxError(f"invalid pane_id: {pane_id!r}")
        self.run("set-option", "-pu", "-t", pane_id, option, check=False)

    def get_allow_passthrough(self, pane_id: str) -> str:
        if not PANE_ID_RE.fullmatch(pane_id):
            raise TmuxError(f"invalid pane_id: {pane_id!r}")
        res = self.run("show-options", "-pAv", "-t", pane_id, "allow-passthrough", check=False)
        if res.returncode != 0:
            return "unknown"
        return res.stdout.strip() or "unknown"

    def get_global_option(self, option: str) -> Optional[str]:
        res = self.run("show-options", "-gv", option, check=False)
        if res.returncode != 0:
            return None
        val = res.stdout.strip()
        return val if val else None

    def set_global_option(self, option: str, value: str) -> None:
        self.run("set-option", "-g", option, value)

    def get_window_option(self, window_id: str, option: str) -> Optional[str]:
        if not WINDOW_ID_RE.fullmatch(window_id):
            raise TmuxError(f"invalid window_id: {window_id!r}")
        res = self.run("show-options", "-wv", "-t", window_id, option, check=False)
        if res.returncode != 0:
            return None
        val = res.stdout.rstrip("\r\n")
        return val if val else None

    def set_window_option(self, window_id: str, option: str, value: str) -> None:
        if not WINDOW_ID_RE.fullmatch(window_id):
            raise TmuxError(f"invalid window_id: {window_id!r}")
        self.run("set-option", "-w", "-t", window_id, option, value)

    def unset_window_option(self, window_id: str, option: str) -> None:
        if not WINDOW_ID_RE.fullmatch(window_id):
            raise TmuxError(f"invalid window_id: {window_id!r}")
        self.run("set-option", "-wu", "-t", window_id, option, check=False)

    def get_global_window_option(self, option: str) -> Optional[str]:
        res = self.run("show-options", "-gwv", option, check=False)
        if res.returncode != 0:
            return None
        val = res.stdout.strip()
        return val if val else None

    def set_global_window_option(self, option: str, value: str) -> None:
        self.run("set-option", "-gw", option, value)

    def rename_window(self, window_id: str, name: str) -> None:
        if not WINDOW_ID_RE.fullmatch(window_id):
            raise TmuxError(f"invalid window_id: {window_id!r}")
        self.run("rename-window", "-t", window_id, name)

    def list_all_clients(self) -> List[ClientInfo]:
        fmt = "\t".join([
            "#{client_tty}",
            "#{session_id}",
            "#{client_session}",
            "#{client_control_mode}",
            "#{client_termname}",
            "#{client_termtype}",
            "#{client_flags}",
        ])
        out = self.run("list-clients", "-F", fmt, check=False).stdout
        clients: List[ClientInfo] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                continue
            tty, s_id, s_name, cmode, termname, termtype, flags = parts
            clients.append(ClientInfo(
                tty=tty,
                session_id=s_id,
                session_name=s_name,
                control_mode=(cmode != "0"),
                termname=termname,
                termtype=termtype,
                flags=flags,
            ))
        return clients

    def list_all_windows(self, session_filter: Optional[str] = None) -> List[Tuple[str, str, str, str]]:
        """Return list of ``(session_id, session_name, window_id, window_name)``."""
        fmt = "#{session_id}\t#{session_name}\t#{window_id}\t#{window_name}"
        args = ["list-windows", "-a", "-F", fmt]
        if session_filter:
            args = ["list-windows", "-t", session_filter, "-F", fmt]
        out = self.run(*args, check=False).stdout
        rows: List[Tuple[str, str, str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                rows.append((parts[0], parts[1], parts[2], parts[3]))
        return rows

    def list_pane_details(self) -> List[PaneRuntimeInfo]:
        """Return live pane runtime metadata across all sessions in a single tmux call."""
        fmt = "\t".join([
            "#{pane_id}",
            "#{session_id}",
            "#{window_id}",
            "#{window_active}",
            "#{pane_active}",
            "#{pane_current_command}",
            "#{pane_current_path}",
            f"#{{{PROVIDER_SESSION_OPTION}}}",
        ])
        out = self.run("list-panes", "-a", "-F", fmt, check=False).stdout
        infos: List[PaneRuntimeInfo] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            p_id, s_id, w_id, w_act, p_act, cmd, path = parts[:7]
            prov_sid = parts[7] if len(parts) > 7 else ""
            if not PANE_ID_RE.fullmatch(p_id):
                continue
            infos.append(PaneRuntimeInfo(
                pane_id=p_id,
                session_id=s_id,
                window_id=w_id,
                window_active=(w_act == "1"),
                pane_active=(p_act == "1"),
                current_command=cmd,
                current_path=path,
                provider_session_id=prov_sid,
            ))
        return infos

    def set_global_hook(self, hook_name: str, command: str, *, window_scope: bool = False) -> None:
        flag = "-gw" if window_scope else "-g"
        self.run("set-hook", flag, hook_name, command)

    def unset_global_hook(self, hook_name: str, *, window_scope: bool = False) -> None:
        flag = "-gwu" if window_scope else "-gu"
        self.run("set-hook", flag, hook_name, check=False)

    def list_global_hooks(self) -> List[str]:
        lines: List[str] = []
        for flag in ("-g", "-gw"):
            res = self.run("show-hooks", flag, check=False)
            if res.returncode == 0:
                lines.extend(line for line in res.stdout.splitlines() if line.strip())
        return lines
