"""Per-client OSC 7501 delivery cache, delta synchronization, and dead-pane GC."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set

from tmux_ai_status.models import (
    ClientInfo,
    DeliveryAttempt,
    PaneContext,
    PaneRecord,
    STATE_CLEARED,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_UNKNOWN,
)
from tmux_ai_status.terminals.iterm2 import (
    TerminalTransportError,
    is_supported_direct_client,
    write_tty,
)
from tmux_ai_status.terminals.osc7501 import (
    encode_clear,
    encode_raw_osc7501,
    osc_state_for_internal,
    task_id_for_pane,
)
from tmux_ai_status.tmux.client import TmuxClient, TmuxError


def desired_osc_state(record: PaneRecord) -> Optional[str]:
    """Return the OSC 7501 state to display for ``record``, or None if it should be cleared."""
    if record.state in (STATE_CLEARED, STATE_UNKNOWN):
        return None
    # Acknowledged terminal states stay preserved in tmux store diagnostics,
    # while displaying as idle in iTerm2 so completed/error alerts subside.
    if record.state in (STATE_DONE, STATE_ERROR) and not record.unread:
        return STATE_IDLE
    return osc_state_for_internal(record.state)


def build_task_title(session_name: str, window_name: str, pane_id: str, app: str) -> str:
    label_parts = [p for p in (session_name, window_name) if p]
    location = ":".join(label_parts) if label_parts else pane_id
    return f"{location} ({app})"


def cache_entry_for_record(record: PaneRecord, ctx: Optional[PaneContext] = None) -> Optional[Dict[str, Any]]:
    osc_state = desired_osc_state(record)
    if osc_state is None:
        return None
    sname = ctx.session_name if ctx else record.session_name
    wname = ctx.window_name if ctx else record.window_name
    return {
        "pane_id": record.pane_id,
        "osc_state": osc_state,
        "run_id": record.run_id,
        "sequence": record.sequence,
        "app": record.app,
        "title": build_task_title(sname, wname, record.pane_id, record.app),
    }


class ClientDeliveryCache:
    """Bounded per-tmux-server JSON cache tracking tasks currently rendered on each client."""

    def __init__(self, socket_path: str, cache_dir: Optional[Path] = None):
        self.socket_path = socket_path
        if cache_dir is None:
            self.cache_dir = Path(tempfile.gettempdir()) / f"tmux-ai-status-{os.getuid()}"
        else:
            self.cache_dir = Path(cache_dir)
        digest = hashlib.sha256(socket_path.encode("utf-8")).hexdigest()[:16]
        self._cache_path = self.cache_dir / f"client-cache-{digest}.json"
        self._lock_path = self.cache_dir / f"client-cache-{digest}.lock"

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cache_dir, 0o700)
        except OSError:
            pass
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_unlocked(self, server_instance: str) -> Dict[str, Any]:
        if not self._cache_path.exists():
            return {"server_instance": server_instance, "clients": {}}
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"server_instance": server_instance, "clients": {}}
        if not isinstance(data, dict) or data.get("server_instance") != server_instance:
            return {"server_instance": server_instance, "clients": {}}
        clients = data.get("clients")
        if not isinstance(clients, dict):
            clients = {}
        return {"server_instance": server_instance, "clients": clients}

    def _write_unlocked(self, data: Dict[str, Any]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.cache_dir, prefix=".client-cache.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._cache_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def get_client_tasks(self, server_instance: str, client_tty: str) -> Dict[str, Dict[str, Any]]:
        with self._locked():
            data = self._read_unlocked(server_instance)
            cinfo = data["clients"].get(client_tty)
            if not isinstance(cinfo, dict):
                return {}
            tasks = cinfo.get("tasks")
            return dict(tasks) if isinstance(tasks, dict) else {}

    def get_all_clients(self, server_instance: str) -> Dict[str, Dict[str, Any]]:
        with self._locked():
            data = self._read_unlocked(server_instance)
            return {
                tty: dict(cinfo.get("tasks", {}))
                for tty, cinfo in data["clients"].items()
                if isinstance(cinfo, dict)
            }

    def is_already_sent(
        self,
        server_instance: str,
        client_tty: str,
        task_id: str,
        entry: Dict[str, Any],
    ) -> bool:
        with self._locked():
            data = self._read_unlocked(server_instance)
            cinfo = data["clients"].get(client_tty)
            if not isinstance(cinfo, dict):
                return False
            tasks = cinfo.get("tasks")
            if not isinstance(tasks, dict):
                return False
            return tasks.get(task_id) == entry

    def record_sent(
        self,
        server_instance: str,
        client_tty: str,
        session_id: str,
        task_id: str,
        entry: Dict[str, Any],
    ) -> None:
        with self._locked():
            data = self._read_unlocked(server_instance)
            cinfo = data["clients"].setdefault(client_tty, {"session_id": session_id, "tasks": {}})
            cinfo["session_id"] = session_id
            cinfo.setdefault("tasks", {})[task_id] = entry
            self._write_unlocked(data)

    def record_cleared(
        self,
        server_instance: str,
        client_tty: str,
        task_id: str,
    ) -> None:
        with self._locked():
            data = self._read_unlocked(server_instance)
            cinfo = data["clients"].get(client_tty)
            if isinstance(cinfo, dict) and isinstance(cinfo.get("tasks"), dict):
                cinfo["tasks"].pop(task_id, None)
                self._write_unlocked(data)

    def replace_client_state(
        self,
        server_instance: str,
        client_tty: str,
        session_id: str,
        tasks: Dict[str, Dict[str, Any]],
    ) -> None:
        with self._locked():
            data = self._read_unlocked(server_instance)
            data["clients"][client_tty] = {"session_id": session_id, "tasks": dict(tasks)}
            self._write_unlocked(data)

    def prune_clients(self, server_instance: str, live_client_ttys: Iterable[str]) -> int:
        live = set(live_client_ttys)
        with self._locked():
            data = self._read_unlocked(server_instance)
            stale = [tty for tty in data["clients"] if tty not in live]
            for tty in stale:
                data["clients"].pop(tty, None)
            if stale:
                self._write_unlocked(data)
            return len(stale)


@dataclass
class SyncReport:
    clients_checked: int = 0
    cleared: List[DeliveryAttempt] = field(default_factory=list)
    emitted: List[DeliveryAttempt] = field(default_factory=list)
    skipped: List[DeliveryAttempt] = field(default_factory=list)
    failed: List[DeliveryAttempt] = field(default_factory=list)
    pruned_clients: int = 0

    def summary(self) -> str:
        parts = [
            f"clients={self.clients_checked}",
            f"cleared={len(self.cleared)}",
            f"emitted={len(self.emitted)}",
        ]
        if self.skipped:
            parts.append(f"skipped={len(self.skipped)}")
        if self.failed:
            parts.append(f"failed={len(self.failed)}")
        if self.pruned_clients:
            parts.append(f"pruned_clients={self.pruned_clients}")
        return " ".join(parts)


class ClientSynchronizer:
    """Delta-synchronizes tmux pane state to attached iTerm2 clients without churn."""

    def __init__(
        self,
        tmux: TmuxClient,
        cache: ClientDeliveryCache,
        *,
        tty_writer: Callable[[str, bytes], int] = write_tty,
        allow_unknown_termtype: bool = False,
    ):
        self.tmux = tmux
        self.cache = cache
        self.tty_writer = tty_writer
        self.allow_unknown_termtype = allow_unknown_termtype

    def sync_clients(
        self,
        records_by_pane: Dict[str, PaneRecord],
        *,
        client_tty: Optional[str] = None,
        force: bool = False,
    ) -> SyncReport:
        report = SyncReport()
        server_instance = self.tmux.get_server_instance()
        all_clients = self.tmux.list_all_clients()
        report.pruned_clients = self.cache.prune_clients(server_instance, [c.tty for c in all_clients])

        targets = [c for c in all_clients if client_tty is None or c.tty == client_tty]
        report.clients_checked = len(targets)

        for client in targets:
            ok, reason = is_supported_direct_client(
                client, allow_unknown_termtype=self.allow_unknown_termtype
            )
            if not ok:
                report.skipped.append(
                    DeliveryAttempt(target=client.tty, route="client-tty", status="skipped", detail=reason)
                )
                continue

            # Query panes visible/contained in this client's currently attached session
            # (tmux list-panes -s automatically includes linked windows in this session).
            try:
                session_panes = self.tmux.list_all_panes(session_filter=client.session_id)
            except TmuxError:
                session_panes = []

            desired: Dict[str, Dict[str, Any]] = {}
            for pctx in session_panes:
                rec = records_by_pane.get(pctx.pane_id)
                if rec is None or rec.server_instance != server_instance:
                    continue
                entry = cache_entry_for_record(rec, pctx)
                if entry is None:
                    continue
                tid = task_id_for_pane(server_instance, pctx.pane_id)
                desired[tid] = entry

            cached = self.cache.get_client_tasks(server_instance, client.tty)
            new_cached = dict(cached)

            # 1. Clear stale task IDs that no longer belong to this session.
            for stale_tid in sorted(tid for tid in cached if tid not in desired):
                try:
                    self.tty_writer(client.tty, encode_clear(stale_tid, dcs=False))
                    new_cached.pop(stale_tid, None)
                    report.cleared.append(
                        DeliveryAttempt(target=client.tty, route="client-tty", status="sent", detail=stale_tid)
                    )
                except (TerminalTransportError, OSError) as exc:
                    report.failed.append(
                        DeliveryAttempt(
                            target=client.tty, route="client-tty", status="failed", detail=str(exc) or type(exc).__name__
                        )
                    )

            # 2. Emit only new or changed tasks (or all desired if force=True).
            for tid, entry in sorted(desired.items()):
                if not force and cached.get(tid) == entry:
                    continue
                pkt = encode_raw_osc7501(
                    entry["osc_state"],
                    task_id=tid,
                    app=entry["app"],
                    title=entry["title"],
                )
                try:
                    self.tty_writer(client.tty, pkt)
                    new_cached[tid] = entry
                    report.emitted.append(
                        DeliveryAttempt(target=client.tty, route="client-tty", status="sent", detail=tid)
                    )
                except (TerminalTransportError, OSError) as exc:
                    report.failed.append(
                        DeliveryAttempt(
                            target=client.tty, route="client-tty", status="failed", detail=str(exc) or type(exc).__name__
                        )
                    )

            self.cache.replace_client_state(server_instance, client.tty, client.session_id, new_cached)

        return report

    def gc_dead_panes(self, explicit_pane_id: Optional[str] = None) -> SyncReport:
        """Clear cached iTerm2 tasks for panes that no longer exist on the tmux server."""
        report = SyncReport()
        server_instance = self.tmux.get_server_instance()
        live_panes: Set[str] = {p.pane_id for p in self.tmux.list_all_panes()}
        live_clients = {c.tty: c for c in self.tmux.list_all_clients()}
        report.pruned_clients = self.cache.prune_clients(server_instance, live_clients.keys())

        explicit_tid = None
        if explicit_pane_id and explicit_pane_id not in live_panes:
            try:
                explicit_tid = task_id_for_pane(server_instance, explicit_pane_id)
            except ValueError:
                explicit_tid = None

        cached_by_client = self.cache.get_all_clients(server_instance)
        report.clients_checked = len(live_clients)

        for tty, client in live_clients.items():
            ok, reason = is_supported_direct_client(
                client, allow_unknown_termtype=self.allow_unknown_termtype
            )
            if not ok:
                report.skipped.append(
                    DeliveryAttempt(target=tty, route="client-tty", status="skipped", detail=reason)
                )
                continue

            client_tasks = dict(cached_by_client.get(tty, {}))
            stale_ids = [
                tid
                for tid, entry in client_tasks.items()
                if entry.get("pane_id") not in live_panes
            ]
            if explicit_tid and explicit_tid in client_tasks and explicit_tid not in stale_ids:
                stale_ids.append(explicit_tid)

            for tid in sorted(stale_ids):
                try:
                    self.tty_writer(tty, encode_clear(tid, dcs=False))
                    client_tasks.pop(tid, None)
                    report.cleared.append(
                        DeliveryAttempt(target=tty, route="client-tty", status="sent", detail=tid)
                    )
                except (TerminalTransportError, OSError) as exc:
                    report.failed.append(
                        DeliveryAttempt(
                            target=tty, route="client-tty", status="failed", detail=str(exc) or type(exc).__name__
                        )
                    )
            if stale_ids:
                self.cache.replace_client_state(server_instance, tty, client.session_id, client_tasks)

        return report
