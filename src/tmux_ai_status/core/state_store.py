"""Pane-level runtime state store backed by tmux user options with per-server locking."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from tmux_ai_status.models import PaneContext, PaneRecord
from tmux_ai_status.tmux.client import TmuxClient

OPTION_RECORD = "@ai_status_record"
OPTION_STATE = "@ai_status"


class TmuxPaneStateStore:
    """Stores per-pane AI task state in tmux pane user options, serialized per server."""

    def __init__(self, tmux: TmuxClient, lock_dir: Optional[Path] = None):
        self.tmux = tmux
        if lock_dir is None:
            base = Path(tempfile.gettempdir()) / f"tmux-ai-status-{os.getuid()}"
        else:
            base = Path(lock_dir)
        self.lock_dir = base

    def _lock_path(self) -> Path:
        digest = hashlib.sha256(self.tmux.socket_path.encode("utf-8")).hexdigest()[:16]
        return self.lock_dir / f"server-{digest}.lock"

    @contextlib.contextmanager
    def _server_lock(self) -> Iterator[None]:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.lock_dir, 0o700)
        except OSError:
            pass
        lock_file = self._lock_path()
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _parse_record(self, raw: Optional[str], expected_server: Optional[str] = None) -> Optional[PaneRecord]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        record = PaneRecord.from_dict(data)
        if record is None:
            return None
        if expected_server and record.server_instance != expected_server:
            return None
        return record

    def get_pane(self, pane_id: str, expected_server: Optional[str] = None) -> Optional[PaneRecord]:
        raw = self.tmux.get_pane_option(pane_id, OPTION_RECORD)
        return self._parse_record(raw, expected_server=expected_server)

    def put_pane(self, record: PaneRecord) -> None:
        encoded = json.dumps(record.to_dict(), ensure_ascii=False, separators=(",", ":"))
        self.tmux.set_pane_option(record.pane_id, OPTION_RECORD, encoded)
        self.tmux.set_pane_option(record.pane_id, OPTION_STATE, record.state)

    def clear_pane(self, pane_id: str) -> Optional[PaneRecord]:
        with self._server_lock():
            existing = self.get_pane(pane_id)
            self.tmux.unset_pane_option(pane_id, OPTION_RECORD)
            self.tmux.unset_pane_option(pane_id, OPTION_STATE)
            return existing

    def update_pane(
        self,
        ctx: PaneContext,
        updater: Callable[[Optional[PaneRecord]], Tuple[PaneRecord, bool]],
    ) -> Tuple[PaneRecord, bool]:
        """Atomically read, transform, and persist a pane's state under the per-server lock."""
        with self._server_lock():
            current = self.get_pane(ctx.pane_id, expected_server=ctx.server_instance)
            updated, changed = updater(current)
            if current is None or updated != current:
                self.put_pane(updated)
            return updated, changed

    def list_records(self, session_filter: Optional[str] = None) -> List[PaneRecord]:
        panes = self.tmux.list_all_panes(session_filter=session_filter)
        records: List[PaneRecord] = []
        for pane_ctx in panes:
            rec = self.get_pane(pane_ctx.pane_id, expected_server=pane_ctx.server_instance)
            if rec is not None:
                records.append(rec)
        return records
