"""Notification router separating event source panes from outer terminal clients.

Implements ADR-0001:
- Route B (default in ``auto`` / ``client-tty``): resolve all sessions containing the
  pane's window (supporting linked windows), deduplicate attached non-control-mode
  iTerm2 clients, and write native (non-DCS) OSC 7501 with an independent task ID.
- Route C (restricted fallback in ``auto``): if no eligible direct client was reached,
  and the source pane itself is visible with ``allow-passthrough`` set to ``on`` or
  ``all``, write DCS-wrapped OSC 7501 to the source pane TTY (never the focused pane).
- Route A (explicit ``passthrough`` mode): write DCS-wrapped OSC 7501 to the source
  pane TTY directly (requires ``allow-passthrough all`` for hidden panes).
"""
from __future__ import annotations

from typing import Callable, List, Optional

from tmux_ai_status.core.client_sync import (
    ClientDeliveryCache,
    build_task_title,
    cache_entry_for_record,
    desired_osc_state,
)
from tmux_ai_status.models import (
    ClientInfo,
    DeliveryAttempt,
    DeliveryReport,
    PaneContext,
    PaneRecord,
)
from tmux_ai_status.terminals.iterm2 import (
    TerminalTransportError,
    is_supported_direct_client,
    write_tty,
)
from tmux_ai_status.terminals.osc7501 import (
    encode_clear,
    encode_dcs_osc7501,
    encode_raw_osc7501,
    task_id_for_pane,
)
from tmux_ai_status.tmux.client import TmuxClient, TmuxError

VALID_ROUTES = frozenset({"auto", "client-tty", "passthrough"})


def _build_title(ctx: PaneContext, record: PaneRecord) -> str:
    return build_task_title(ctx.session_name, ctx.window_name, ctx.pane_id, record.app)


class StatusRouter:
    """Routes pane status updates and scoped clears to the right outer terminal clients."""

    def __init__(
        self,
        tmux: TmuxClient,
        *,
        route_mode: str = "auto",
        tty_writer: Callable[[str, bytes], int] = write_tty,
        allow_unknown_termtype: bool = False,
        client_cache: Optional[ClientDeliveryCache] = None,
    ):
        if route_mode not in VALID_ROUTES:
            raise ValueError(f"unsupported route_mode: {route_mode!r}")
        self.tmux = tmux
        self.route_mode = route_mode
        self.tty_writer = tty_writer
        self.allow_unknown_termtype = allow_unknown_termtype
        self.client_cache = client_cache

    def _collect_clients_for_window(self, window_id: str, fallback_session_id: str) -> List[ClientInfo]:
        try:
            session_ids = self.tmux.list_sessions_for_window(window_id)
        except TmuxError:
            session_ids = [fallback_session_id]
        if not session_ids:
            session_ids = [fallback_session_id]

        deduped: List[ClientInfo] = []
        seen_ttys = set()
        for sid in session_ids:
            try:
                clients = self.tmux.list_clients_for_session(sid)
            except TmuxError:
                continue
            for client in clients:
                if client.tty and client.tty not in seen_ttys:
                    seen_ttys.add(client.tty)
                    deduped.append(client)
        return deduped

    def _deliver_via_client_ttys(
        self,
        clients: List[ClientInfo],
        raw_packet: bytes,
        report: DeliveryReport,
        *,
        server_instance: Optional[str] = None,
        task_id: Optional[str] = None,
        cache_entry: Optional[dict] = None,
        is_clear: bool = False,
    ) -> None:
        report.targets_found = len(clients)
        for client in clients:
            supported, reason = is_supported_direct_client(
                client, allow_unknown_termtype=self.allow_unknown_termtype
            )
            if not supported:
                report.skipped.append(
                    DeliveryAttempt(target=client.tty, route="client-tty", status="skipped", detail=reason)
                )
                continue
            if (
                not is_clear
                and self.client_cache is not None
                and server_instance
                and task_id
                and cache_entry is not None
                and self.client_cache.is_already_sent(server_instance, client.tty, task_id, cache_entry)
            ):
                report.skipped.append(
                    DeliveryAttempt(target=client.tty, route="client-tty", status="skipped", detail="dedup")
                )
                continue
            try:
                self.tty_writer(client.tty, raw_packet)
                report.delivered.append(
                    DeliveryAttempt(target=client.tty, route="client-tty", status="sent", detail=reason)
                )
                if self.client_cache is not None and server_instance and task_id:
                    if is_clear:
                        self.client_cache.record_cleared(server_instance, client.tty, task_id)
                    elif cache_entry is not None:
                        self.client_cache.record_sent(
                            server_instance, client.tty, client.session_id, task_id, cache_entry
                        )
            except (TerminalTransportError, OSError) as exc:
                detail = str(exc) or type(exc).__name__
                report.failed.append(
                    DeliveryAttempt(target=client.tty, route="client-tty", status="failed", detail=detail)
                )

    def _deliver_via_source_pane_dcs(
        self,
        ctx: PaneContext,
        dcs_packet: bytes,
        report: DeliveryReport,
        *,
        require_visible: bool,
    ) -> None:
        passthrough = self.tmux.get_allow_passthrough(ctx.pane_id)
        if passthrough == "off":
            report.skipped.append(
                DeliveryAttempt(target=ctx.pane_tty, route="pane-dcs", status="skipped", detail="passthrough_off")
            )
            return
        if require_visible and not ctx.window_active and passthrough != "all":
            report.skipped.append(
                DeliveryAttempt(target=ctx.pane_tty, route="pane-dcs", status="skipped", detail="pane_hidden")
            )
            return
        if not ctx.window_active and passthrough != "all":
            report.skipped.append(
                DeliveryAttempt(
                    target=ctx.pane_tty, route="pane-dcs", status="skipped", detail="passthrough_not_all"
                )
            )
            return

        report.targets_found = max(report.targets_found, 1)
        try:
            self.tty_writer(ctx.pane_tty, dcs_packet)
            report.delivered.append(
                DeliveryAttempt(target=ctx.pane_tty, route="pane-dcs", status="sent", detail=passthrough)
            )
        except (TerminalTransportError, OSError) as exc:
            detail = str(exc) or type(exc).__name__
            report.failed.append(
                DeliveryAttempt(target=ctx.pane_tty, route="pane-dcs", status="failed", detail=detail)
            )

    def route_record(
        self,
        ctx: PaneContext,
        record: PaneRecord,
        *,
        stored: bool = True,
        changed: bool = True,
        store_error: Optional[str] = None,
    ) -> DeliveryReport:
        task_id = task_id_for_pane(ctx.server_instance, ctx.pane_id)
        report = DeliveryReport(
            stored=stored,
            changed=changed,
            route_mode=self.route_mode,
            task_id=task_id,
            store_error=store_error,
        )
        if not changed:
            return report

        osc_state = desired_osc_state(record)
        if osc_state is None:
            return self.route_clear(ctx, task_id=task_id, stored=stored)

        title = _build_title(ctx, record)
        entry = cache_entry_for_record(record, ctx)
        if self.route_mode == "passthrough":
            dcs_packet = encode_dcs_osc7501(osc_state, task_id=task_id, app=record.app, title=title)
            self._deliver_via_source_pane_dcs(ctx, dcs_packet, report, require_visible=False)
            return report

        # Route B: explicit client TTY routing
        clients = self._collect_clients_for_window(ctx.window_id, ctx.session_id)
        raw_packet = encode_raw_osc7501(osc_state, task_id=task_id, app=record.app, title=title)
        self._deliver_via_client_ttys(
            clients,
            raw_packet,
            report,
            server_instance=ctx.server_instance,
            task_id=task_id,
            cache_entry=entry,
            is_clear=False,
        )

        # Route C: restricted visible-pane DCS fallback (auto mode only, when Route B
        # delivered to 0 clients despite attached clients existing and wasn't deduped).
        non_dedup_skip = any(a.detail != "dedup" for a in report.skipped) or bool(report.failed)
        if (
            self.route_mode == "auto"
            and report.sent_count == 0
            and clients
            and non_dedup_skip
            and ctx.window_active
        ):
            dcs_packet = encode_dcs_osc7501(osc_state, task_id=task_id, app=record.app, title=title)
            self._deliver_via_source_pane_dcs(ctx, dcs_packet, report, require_visible=True)

        return report

    def route_clear(
        self,
        ctx: PaneContext,
        *,
        task_id: Optional[str] = None,
        stored: bool = True,
    ) -> DeliveryReport:
        tid = task_id or task_id_for_pane(ctx.server_instance, ctx.pane_id)
        report = DeliveryReport(
            stored=stored,
            changed=True,
            route_mode=self.route_mode,
            task_id=tid,
        )
        if self.route_mode == "passthrough":
            self._deliver_via_source_pane_dcs(
                ctx, encode_clear(tid, dcs=True), report, require_visible=False
            )
            return report

        clients = self._collect_clients_for_window(ctx.window_id, ctx.session_id)
        self._deliver_via_client_ttys(
            clients,
            encode_clear(tid, dcs=False),
            report,
            server_instance=ctx.server_instance,
            task_id=tid,
            is_clear=True,
        )

        if self.route_mode == "auto" and report.sent_count == 0 and clients and ctx.window_active:
            self._deliver_via_source_pane_dcs(
                ctx, encode_clear(tid, dcs=True), report, require_visible=True
            )
        return report
