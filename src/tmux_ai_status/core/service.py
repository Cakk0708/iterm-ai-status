"""High-level orchestration service combining providers, state store, router, sync, and logging."""
from __future__ import annotations

import datetime
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from tmux_ai_status.core.aggregator import SessionSummary, aggregate_sessions
from tmux_ai_status.core.client_sync import ClientDeliveryCache, ClientSynchronizer, SyncReport
from tmux_ai_status.core.notifier import (
    VALID_OVERRIDE_MODES,
    load_notifier_config,
    notification_source,
    spawn_async_notify_worker,
)
from tmux_ai_status.core.router import StatusRouter, VALID_ROUTES
from tmux_ai_status.core.state_machine import apply_event
from tmux_ai_status.core.state_store import TmuxPaneStateStore
from tmux_ai_status.core.summarizer import (
    SUMMARY_INPUT_HASH_OPTION,
    SUMMARY_RUN_OPTION,
    can_auto_rename_window,
    compute_summary_fingerprint,
    load_summarizer_config,
    spawn_async_summary_worker,
)
from tmux_ai_status.models import (
    ACTIVE_RUN_STATES,
    DeliveryReport,
    PaneContext,
    PaneRecord,
    STATE_UNKNOWN,
    STATE_DONE,
    STATE_ERROR,
    StatusEvent,
)
from tmux_ai_status.providers import antigravity as _antigravity  # noqa: F401 - register built-in
from tmux_ai_status.providers import claude as _claude  # noqa: F401 - register built-in
from tmux_ai_status.providers import codex as _codex  # noqa: F401 - register built-in
from tmux_ai_status.providers.base import ProviderAdapter, get_provider
from tmux_ai_status.tmux.client import TmuxClient, TmuxError
from tmux_ai_status.tmux.titles import refresh_titles
from tmux_ai_status.tmux.status_line import maybe_rename_window, refresh_window_badges

DEFAULT_CONFIG_DIR = Path.home() / ".gemini" / "config"
DEFAULT_LOG_PATH = DEFAULT_CONFIG_DIR / "agy-iterm-status-plugin.log"
MAX_LOG_BYTES = 128 * 1024


class SafeLogger:
    """Privacy-preserving diagnostic logger (metadata only; never prompts or transcripts)."""

    def __init__(self, log_path: Optional[Path] = None):
        env_log = os.environ.get("TMUX_AI_STATUS_LOG", "").strip()
        if log_path is not None:
            self.log_path = Path(log_path)
        elif env_log:
            self.log_path = Path(env_log)
        else:
            self.log_path = DEFAULT_LOG_PATH

    def write(self, event: str, state: str, detail: str) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > MAX_LOG_BYTES:
                os.replace(self.log_path, self.log_path.with_suffix(".log.old"))
            stamp = datetime.datetime.now().isoformat(timespec="seconds")
            line = f"{stamp} {event} {state} {detail}\n"
            fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass


def _resolve_tmux_notify_override(tmux: TmuxClient, pane_id: str) -> str:
    """Resolve optional tmux @ai-status-notify override (pane -> window -> session -> global)."""
    try:
        res = tmux.run("display-message", "-p", "-t", pane_id, "#{@ai-status-notify}")
        raw = res.stdout if isinstance(getattr(res, "stdout", None), str) else ""
        val = raw.strip().lower()
        if val in VALID_OVERRIDE_MODES:
            return val
    except (TmuxError, OSError, AttributeError):
        pass
    return ""


def resolve_route_mode(
    tmux: Optional[TmuxClient] = None,
    explicit: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    if explicit and explicit in VALID_ROUTES:
        return explicit
    source = os.environ if env is None else env
    env_mode = source.get("TMUX_AI_STATUS_ROUTE", "").strip()
    if env_mode in VALID_ROUTES:
        return env_mode
    if tmux is not None:
        opt = tmux.get_global_option("@ai-status-route")
        if opt in VALID_ROUTES:
            return opt
    return "auto"


class StatusService:
    """Coordinates provider hook parsing, pane state persistence, routing, sync, and diagnostics."""

    def __init__(
        self,
        tmux: TmuxClient,
        *,
        store: Optional[TmuxPaneStateStore] = None,
        router: Optional[StatusRouter] = None,
        client_cache: Optional[ClientDeliveryCache] = None,
        logger: Optional[SafeLogger] = None,
        route_mode: Optional[str] = None,
        allow_unknown_termtype: bool = False,
        summarizer_config_path: Optional[Path] = None,
        notifier_config_path: Optional[Path] = None,
    ):
        self.tmux = tmux
        self.store = store or TmuxPaneStateStore(tmux)
        self.summarizer_config_path = summarizer_config_path
        self.notifier_config_path = notifier_config_path
        self.client_cache = client_cache or ClientDeliveryCache(
            tmux.socket_path, cache_dir=self.store.lock_dir
        )
        resolved_route = resolve_route_mode(tmux, explicit=route_mode)
        if router is not None:
            self.router = router
            if self.router.client_cache is None:
                self.router.client_cache = self.client_cache
        else:
            self.router = StatusRouter(
                tmux,
                route_mode=resolved_route,
                allow_unknown_termtype=allow_unknown_termtype,
                client_cache=self.client_cache,
            )
        self.synchronizer = ClientSynchronizer(
            tmux,
            self.client_cache,
            tty_writer=self.router.tty_writer,
            allow_unknown_termtype=self.router.allow_unknown_termtype,
        )
        self.logger = logger or SafeLogger()

    def refresh_displays(self, window_ids: Optional[List[str]] = None, *, ascii_only: bool = False) -> int:
        # Serialize snapshot + write so an older hook cannot publish stale counters.
        with self.store.server_lock():
            records = self.store.list_records()
            fmt = (
                "#{==:#{@ai-status-ascii},on}|#{==:#{@ai-status-show-background},off}|"
                "#{==:#{@ai-status-show-provider},on}|#{==:#{@ai-status-hide-acknowledged},off}"
            )
            options = self.tmux.run("display-message", "-p", fmt).stdout.strip()
            ascii_mode, merge_background, provider, include_read = options.split("|")
            if include_read == "1":
                records = [replace(r, unread=True) if r.state in (STATE_DONE, STATE_ERROR) else r
                           for r in records]
            ascii_only = ascii_only or ascii_mode == "1"
            refresh_titles(self.tmux, records, ascii_only=ascii_only, show_background=merge_background != "1")
            return len(refresh_window_badges(
                self.tmux, records, window_ids=window_ids, ascii_only=ascii_only,
                show_background=merge_background != "1", show_provider=provider == "1",
            ))

    def _refresh_badges_safe(self, window_ids: Optional[List[str]] = None) -> None:
        try:
            self.refresh_displays(window_ids)
        except (TmuxError, OSError):
            pass

    def process_event(
        self,
        pane_id: str,
        event: StatusEvent,
    ) -> Tuple[Optional[PaneRecord], DeliveryReport]:
        """Persist ``event`` on ``pane_id`` first, then route to outer clients."""
        ctx = self.tmux.get_pane_context(pane_id)

        # Check whether LLM summarizer is configured & enabled.
        # When enabled, we skip local raw-prompt truncation ("direct display") and
        # asynchronously spawn the LLM worker once per new run_id.
        summarizer_cfg = load_summarizer_config(self.summarizer_config_path)
        if not summarizer_cfg.is_ready and event.task_label:
            try:
                new_name = maybe_rename_window(
                    self.tmux,
                    ctx.window_id,
                    ctx.window_name,
                    event.task_label,
                )
                if new_name:
                    ctx = PaneContext(
                        socket_path=ctx.socket_path,
                        server_instance=ctx.server_instance,
                        session_id=ctx.session_id,
                        session_name=ctx.session_name,
                        window_id=ctx.window_id,
                        window_name=new_name,
                        window_active=ctx.window_active,
                        pane_id=ctx.pane_id,
                        pane_tty=ctx.pane_tty,
                    )
            except (TmuxError, OSError):
                pass

        record: Optional[PaneRecord] = None
        changed = True
        stored = True
        store_error: Optional[str] = None
        try:
            record, changed = self.store.update_pane(
                ctx, lambda current: apply_event(current, event, ctx)
            )
        except (TmuxError, OSError) as exc:
            stored = False
            store_error = type(exc).__name__
            record, changed = apply_event(None, event, ctx)

        report = self.router.route_record(
            ctx,
            record,
            stored=stored,
            changed=changed,
            store_error=store_error,
        )
        if stored and changed:
            self._refresh_badges_safe([ctx.window_id])

        # Trigger async LLM window summary on new run_id OR new user input (never blocks hook).
        if summarizer_cfg.is_ready and event.summary_context and record is not None:
            try:
                last_summarized_run = self.tmux.get_window_option(ctx.window_id, SUMMARY_RUN_OPTION)
                last_input_hash = self.tmux.get_window_option(ctx.window_id, SUMMARY_INPUT_HASH_OPTION)
                input_hash = compute_summary_fingerprint(event.summary_context)
                run_changed = last_summarized_run != record.run_id
                input_changed = bool(input_hash) and input_hash != last_input_hash
                if (
                    (run_changed or input_changed)
                    and can_auto_rename_window(self.tmux, ctx.window_id, ctx.window_name)
                ):
                    # Mark run_id & input_hash up front so concurrent tool-loop invocations do not double-spawn.
                    self.tmux.set_window_option(ctx.window_id, SUMMARY_RUN_OPTION, record.run_id)
                    if input_hash:
                        self.tmux.set_window_option(ctx.window_id, SUMMARY_INPUT_HASH_OPTION, input_hash)
                    spawn_async_summary_worker(
                        socket_path=self.tmux.socket_path,
                        window_id=ctx.window_id,
                        run_id=record.run_id,
                        input_hash=input_hash,
                        context=event.summary_context,
                        config_path=summarizer_cfg.config_path,
                        work_dir=self.store.lock_dir,
                    )
            except (TmuxError, OSError):
                pass

        detail_parts = [f"pane={ctx.pane_id}", report.summary()]
        # Trigger async audio / TTS notification on meaningful state transitions (never blocks hook).
        if changed and record is not None:
            try:
                notifier_cfg = load_notifier_config(self.notifier_config_path)
                override_mode = _resolve_tmux_notify_override(self.tmux, ctx.pane_id) if notifier_cfg.enabled else ""
                if notifier_cfg.should_notify(
                    record.state,
                    window_active=ctx.window_active,
                    override_mode=override_mode or None,
                ):
                    detail_parts.append(notification_source(record.provider, record.run_id))
                    queued = spawn_async_notify_worker(
                        pane_id=ctx.pane_id,
                        state=record.state,
                        session_name=ctx.session_name,
                        window_name=ctx.window_name,
                        provider=record.app or record.provider,
                        source_provider=record.provider,
                        run_id=record.run_id,
                        window_active=ctx.window_active,
                        override_mode=override_mode,
                        log_path=self.logger.log_path,
                        config_path=notifier_cfg.config_path,
                        work_dir=self.store.lock_dir,
                    )
                    detail_parts.append("notify=queued" if queued else "notify=failed")
            except OSError:
                detail_parts.append("notify=failed")

        if event.reason:
            detail_parts.append(f"reason={event.reason}")
        if event.fully_idle is not None:
            detail_parts.append(f"fullyIdle={event.fully_idle}")
        self.logger.write(event.event_name, record.state, " ".join(detail_parts))
        return record, report

    def handle_hook_payload(
        self,
        provider_name: str,
        payload: Mapping[str, Any],
        pane_id: str,
        *,
        provider: Optional[ProviderAdapter] = None,
    ) -> Tuple[Dict[str, Any], Optional[DeliveryReport]]:
        adapter = provider or get_provider(provider_name)
        response = adapter.hook_response(payload)

        skip_reason = adapter.should_skip_delivery()
        if skip_reason:
            event_name = (
                str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
                if isinstance(payload, Mapping)
                else "unknown"
            )
            self.logger.write(event_name or "unknown", "-", f"skipped ({skip_reason})")
            return response, None

        event = adapter.parse_hook(payload)
        if event is None:
            return response, None

        _, report = self.process_event(pane_id, event)
        return response, report

    def clear_pane(self, pane_id: str) -> DeliveryReport:
        ctx = self.tmux.get_pane_context(pane_id)
        self.store.clear_pane(pane_id)
        report = self.router.route_clear(ctx, stored=True)
        self._refresh_badges_safe([ctx.window_id])
        self.logger.write("clear", "cleared", f"pane={ctx.pane_id} {report.summary()}")
        return report

    def ack_pane(self, pane_id: str) -> Tuple[Optional[PaneRecord], Optional[DeliveryReport]]:
        """Mark a pane's state as read/acknowledged without deleting its diagnostic record."""
        ctx = self.tmux.get_pane_context(pane_id)
        now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

        acknowledged = False

        def _ack_updater(current: Optional[PaneRecord]) -> Tuple[PaneRecord, bool]:
            nonlocal acknowledged
            if current is None:
                raise LookupError("no_record")
            if not current.unread:
                return current, False
            acknowledged = True
            updated = PaneRecord(
                schema_version=current.schema_version,
                server_instance=current.server_instance,
                session_id=ctx.session_id,
                window_id=ctx.window_id,
                pane_id=ctx.pane_id,
                provider=current.provider,
                app=current.app,
                run_id=current.run_id,
                state=current.state,
                sequence=current.sequence + 1,
                updated_at=now,
                unread=False,
                reason=current.reason,
                session_name=ctx.session_name,
                window_name=ctx.window_name,
            )
            return updated, True

        try:
            record, changed = self.store.update_pane(ctx, _ack_updater)
        except LookupError:
            return None, None

        report = self.router.route_record(ctx, record, stored=True, changed=changed)
        if acknowledged:
            self._refresh_badges_safe([ctx.window_id])
            self.logger.write("ack", record.state, f"pane={ctx.pane_id} {report.summary()}")
        return record, report

    def ack_scope(
        self,
        *,
        pane: Optional[str] = None,
        window: Optional[str] = None,
        session: Optional[str] = None,
    ) -> List[Tuple[str, DeliveryReport]]:
        results: List[Tuple[str, DeliveryReport]] = []
        if pane:
            _, rep = self.ack_pane(pane)
            if rep is not None:
                results.append((pane, rep))
            return results

        records = self.list_status(session=session)
        for rec in records:
            if window and rec.window_id != window:
                continue
            if not rec.unread:
                continue
            _, rep = self.ack_pane(rec.pane_id)
            if rep is not None:
                results.append((rec.pane_id, rep))
        return results

    def sync(self, *, client_tty: Optional[str] = None, force: bool = False) -> SyncReport:
        records = self.store.list_records()
        records_by_pane = {r.pane_id: r for r in records}
        report = self.synchronizer.sync_clients(records_by_pane, client_tty=client_tty, force=force)
        self._refresh_badges_safe()
        self.logger.write("sync", "-", report.summary())
        return report

    def handle_pane_died(self, pane_id: str) -> Optional[DeliveryReport]:
        """Handle a dead pane (remain-on-exit): mark active runs UNKNOWN and clear OSC."""
        if not pane_id:
            return None
        try:
            ctx = self.tmux.get_pane_context(pane_id)
        except TmuxError:
            # Pane already removed; fall back to GC.
            self.gc_dead_panes(explicit_pane_id=pane_id)
            return None

        existing = self.store.get_pane(pane_id, expected_server=ctx.server_instance)
        if existing is None or existing.state not in ACTIVE_RUN_STATES:
            return None

        ev = StatusEvent(
            provider=existing.provider,
            app=existing.app,
            state=STATE_UNKNOWN,
            event_name="PaneDied",
            reason="PANE_DIED",
            run_id=existing.run_id,
        )
        _, report = self.process_event(pane_id, ev)
        return report

    def gc_dead_panes(self, explicit_pane_id: Optional[str] = None) -> SyncReport:
        report = self.synchronizer.gc_dead_panes(explicit_pane_id=explicit_pane_id)
        self._refresh_badges_safe()
        self.logger.write("gc", "-", report.summary())
        return report

    def handle_tmux_hook_event(
        self,
        event_name: str,
        *,
        client_tty: Optional[str] = None,
        pane_id: Optional[str] = None,
    ) -> str:
        if event_name == "client-attached":
            return self.sync(client_tty=client_tty or None, force=True).summary()
        if event_name == "client-session-changed":
            return self.sync(client_tty=client_tty or None, force=False).summary()
        if event_name == "pane-died":
            rep = self.handle_pane_died(pane_id or "")
            return rep.summary() if rep is not None else "noop"
        if event_name == "pane-exited":
            return self.gc_dead_panes(explicit_pane_id=pane_id or None).summary()
        if event_name in ("window-linked", "window-unlinked", "window-layout-changed"):
            return self.sync().summary()
        if event_name == "after-kill-pane":
            return self.gc_dead_panes().summary()
        return f"ignored({event_name})"

    def list_status(
        self,
        *,
        session: Optional[str] = None,
        pane: Optional[str] = None,
    ) -> List[PaneRecord]:
        if pane:
            ctx = self.tmux.get_pane_context(pane)
            rec = self.store.get_pane(pane, expected_server=ctx.server_instance)
            return [rec] if rec is not None else []
        return self.store.list_records(session_filter=session)

    def summarize(self, *, session: Optional[str] = None) -> List[SessionSummary]:
        return aggregate_sessions(self.list_status(session=session))


def handle_hook_fail_open(
    provider_name: str,
    payload: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    logger: Optional[SafeLogger] = None,
    provider: Optional[ProviderAdapter] = None,
    route_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Fail-open hook handler: always returns valid provider JSON and never raises."""
    log = logger or SafeLogger()
    adapter = provider or get_provider(provider_name)
    event_name = ""
    response: Dict[str, Any] = {}
    try:
        if not isinstance(payload, Mapping):
            raise ValueError("invalid hook payload")
        event_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
        response = adapter.hook_response(payload)

        source = os.environ if env is None else env
        if not (source.get("TMUX") and source.get("TMUX_PANE")):
            return response

        skip_reason = adapter.should_skip_delivery()
        if skip_reason:
            return response

        event = adapter.parse_hook(payload)
        if event is None:
            return response

        tmux, pane_id = TmuxClient.from_env(source)
        resolved_pane = adapter.resolve_pane_id(tmux, pane_id, payload)
        if not resolved_pane:
            return response
        service = StatusService(tmux, logger=log, route_mode=route_mode)
        service.process_event(resolved_pane, event)
    except Exception as exc:
        source = os.environ if env is None else env
        if isinstance(exc, TmuxError):
            detail = " ".join(str(exc).split())[:120]
            pane_hint = source.get("TMUX_PANE", "-") or "-"
            log.write(event_name or "unknown", "-", f"error TmuxError pane={pane_hint} ({detail})")
        else:
            suffix = " (not in tmux)" if not source.get("TMUX_PANE") else ""
            log.write(event_name or "unknown", "-", f"error {type(exc).__name__}{suffix}")
    return response
