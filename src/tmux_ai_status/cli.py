"""Unified CLI for tmux-ai-status."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

from tmux_ai_status import __version__
from tmux_ai_status.core.aggregator import render_window_badge
from tmux_ai_status.core.service import (
    SafeLogger,
    StatusService,
    handle_hook_fail_open,
    resolve_route_mode,
)
from tmux_ai_status.core.summarizer import (
    execute_summary_job,
    init_summarizer_config,
    load_summarizer_config,
    request_llm_summary,
)
from tmux_ai_status.models import STATE_DONE, STATE_WORKING, StatusEvent
from tmux_ai_status.providers.antigravity import legacy_enabled, set_legacy_enabled
from tmux_ai_status.terminals.iterm2 import is_supported_direct_client
from tmux_ai_status.tmux.client import TmuxClient, TmuxError
from tmux_ai_status.tmux.hooks import install_hooks, list_installed_hooks, uninstall_hooks
from tmux_ai_status.tmux.status_line import (
    disable_window_indicators,
    enable_window_indicators,
    is_indicators_enabled,
    refresh_window_badges,
)


def _client_from_args(args: argparse.Namespace) -> tuple[TmuxClient, Optional[str]]:
    socket = getattr(args, "socket", None)
    if socket:
        return TmuxClient(socket), os.environ.get("TMUX_PANE")
    return TmuxClient.from_env()


def _cmd_hook(args: argparse.Namespace) -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = None
    response = handle_hook_fail_open(
        args.provider,
        payload,
        route_mode=args.route,
    )
    print(json.dumps(response))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    tmux, default_pane = _client_from_args(args)
    service = StatusService(tmux)

    if args.summary:
        summaries = service.summarize(session=args.session)
        if args.json:
            print(json.dumps([s.to_dict() for s in summaries], ensure_ascii=False, indent=2))
            return 0
        if not summaries:
            print("No recorded AI task states.")
            return 0
        for sess in summaries:
            print(
                f"[{sess.session_name or sess.session_id}] priority={sess.priority_state} "
                f"waiting={sess.waiting} error={sess.error} unread_done={sess.unread_done} "
                f"working={sess.working} idle={sess.idle}"
            )
            for win in sess.windows:
                badge = render_window_badge(win)
                badge_str = f" {badge}" if badge else ""
                print(
                    f"  {win.window_id}({win.window_name}){badge_str} "
                    f"priority={win.priority_state} panes={win.total_panes}"
                )
        return 0

    pane = args.pane
    session = args.session
    if not pane and not session and args.current:
        pane = default_pane
    records = service.list_status(session=session, pane=pane)
    if args.json:
        print(json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2))
        return 0
    if not records:
        print("No recorded AI task states.")
        return 0
    for rec in records:
        unread = " [unread]" if rec.unread else ""
        reason = f" reason={rec.reason}" if rec.reason else ""
        print(
            f"{rec.session_id}({rec.session_name}) {rec.window_id}({rec.window_name}) "
            f"{rec.pane_id} [{rec.provider}] {rec.state}{unread}{reason} seq={rec.sequence}"
        )
    return 0


def _cmd_test(args: argparse.Namespace) -> int:
    tmux, env_pane = _client_from_args(args)
    pane_id = args.pane or env_pane
    if not pane_id:
        raise TmuxError("missing --pane and $TMUX_PANE")
    service = StatusService(tmux, route_mode=args.route)
    print(f"测试中：向 Pane {pane_id} 发送 working，{args.delay} 秒后发送 done。", flush=True)
    _, rep1 = service.process_event(
        pane_id,
        StatusEvent(provider="antigravity", app="agy", state=STATE_WORKING, event_name="TestWorking"),
    )
    print("working:", rep1.summary(), flush=True)
    time.sleep(args.delay)
    _, rep2 = service.process_event(
        pane_id,
        StatusEvent(provider="antigravity", app="agy", state=STATE_DONE, event_name="TestDone"),
    )
    print("done:", rep2.summary(), flush=True)
    return 0


def _cmd_clear(args: argparse.Namespace) -> int:
    tmux, env_pane = _client_from_args(args)
    pane_id = args.pane or env_pane
    if not pane_id:
        raise TmuxError("missing --pane and $TMUX_PANE")
    service = StatusService(tmux, route_mode=args.route)
    report = service.clear_pane(pane_id)
    print(f"Cleared {pane_id}: {report.summary()}")
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    tmux, env_pane = _client_from_args(args)
    pane = args.pane
    if not pane and not args.window and not args.session:
        pane = env_pane
    service = StatusService(tmux, route_mode=args.route)
    results = service.ack_scope(pane=pane, window=args.window, session=args.session)
    if not results:
        print("No matching unread task to acknowledge.")
        return 0
    for pid, report in results:
        print(f"Acknowledged {pid}: {report.summary()}")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    tmux, _ = _client_from_args(args)
    service = StatusService(tmux)
    report = service.sync(client_tty=args.client, force=args.force)
    print("Sync:", report.summary())
    return 0


def _cmd_gc(args: argparse.Namespace) -> int:
    tmux, _ = _client_from_args(args)
    service = StatusService(tmux)
    report = service.gc_dead_panes(explicit_pane_id=args.pane)
    print("GC:", report.summary())
    return 0


def _cmd_hooks(args: argparse.Namespace) -> int:
    tmux, _ = _client_from_args(args)
    if args.action == "install":
        installed = install_hooks(tmux)
        print(f"Installed {len(installed)} tmux hooks (index 98).")
    elif args.action == "uninstall":
        removed = uninstall_hooks(tmux)
        print(f"Removed {len(removed)} managed tmux hooks.")
    else:
        hooks = list_installed_hooks(tmux)
        if not hooks:
            print("No managed tmux-ai-status hooks installed.")
        else:
            for line in hooks:
                print(line)
    return 0


def _cmd_indicators(args: argparse.Namespace) -> int:
    tmux, _ = _client_from_args(args)
    service = StatusService(tmux)
    if args.action == "enable":
        enable_window_indicators(tmux)
        refresh_window_badges(tmux, service.list_status(), ascii_only=args.ascii)
        print("Window status indicators enabled (status-right untouched).")
    elif args.action == "disable":
        disable_window_indicators(tmux)
        print("Window status indicators disabled and cleared.")
    else:
        updated = refresh_window_badges(tmux, service.list_status(), ascii_only=args.ascii)
        print(f"Refreshed {len(updated)} windows.")
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    if args.provider:
        provider_key = args.provider.strip().lower()
        if provider_key not in ("antigravity", "agy"):
            raise ValueError(f"unsupported provider: {args.provider!r} (supported: antigravity)")
        agy = shutil.which("agy")
        if not agy:
            raise RuntimeError("agy CLI not found on PATH")
        repo_root = Path(__file__).resolve().parents[2]
        build_script = repo_root / "scripts" / "build_provider_bundle.py"
        if build_script.exists():
            bundle_dir = repo_root / "dist" / "tmux-ai-status-antigravity"
            if args.dry_run:
                print(f"[dry-run] build bundle -> {bundle_dir}")
                print(f"[dry-run] agy plugin validate --strict {bundle_dir}")
                print(f"[dry-run] agy plugin install {bundle_dir}")
            else:
                subprocess.run([sys.executable, str(build_script), "--output", str(bundle_dir)], check=True)
                subprocess.run([agy, "plugin", "validate", "--strict", str(bundle_dir)], check=True)
                subprocess.run([agy, "plugin", "install", str(bundle_dir)], check=True)
        else:
            raise RuntimeError("provider bundle builder not available in this installation layout")

    if not args.no_hooks:
        if args.dry_run:
            print("[dry-run] install managed tmux hooks (index 98)")
        else:
            tmux, _ = _client_from_args(args)
            installed = install_hooks(tmux)
            print(f"Installed {len(installed)} managed tmux hooks (index 98).")

    if args.indicators:
        if args.dry_run:
            print("[dry-run] enable optional tmux window status indicators")
        else:
            tmux, _ = _client_from_args(args)
            service = StatusService(tmux)
            enable_window_indicators(tmux)
            refresh_window_badges(tmux, service.list_status(), ascii_only=args.ascii)
            print("Window status indicators enabled (status-right untouched).")

    if legacy_enabled():
        print(
            "Notice: legacy global AGY hook 'iterm2-tmux-status' is still enabled; "
            "new plugin skips duplicate events until you run `tmux-ai-status legacy --disable`."
        )
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    if args.provider:
        provider_key = args.provider.strip().lower()
        if provider_key not in ("antigravity", "agy"):
            raise ValueError(f"unsupported provider: {args.provider!r}")
        agy = shutil.which("agy")
        if args.dry_run:
            print("[dry-run] agy plugin uninstall tmux-ai-status-antigravity")
        elif agy:
            subprocess.run([agy, "plugin", "uninstall", "tmux-ai-status-antigravity"], check=False)

    if args.dry_run:
        print("[dry-run] uninstall managed tmux hooks (index 98) and disable window indicators")
        return 0

    tmux, _ = _client_from_args(args)
    removed = uninstall_hooks(tmux)
    disable_window_indicators(tmux)
    if args.clear_state:
        service = StatusService(tmux)
        for rec in service.list_status():
            service.clear_pane(rec.pane_id)
    print(f"Removed {len(removed)} managed tmux hooks and disabled window indicators.")
    return 0


def _cmd_summarizer(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else None
    if args.action == "init":
        path, created = init_summarizer_config(cfg_path, force=args.force)
        if created:
            print(f"Created summarizer config (mode 0600): {path}")
            print("Fill in `api_key` and set `\"enabled\": true` to activate DeepSeek window summarization.")
        else:
            print(f"Summarizer config already exists (not overwritten): {path}")
            print("Pass --force to reset it.")
        return 0

    cfg = load_summarizer_config(cfg_path)
    if args.action == "status":
        print("Config path:", cfg.config_path)
        print("Exists:", cfg.config_path.exists())
        print("Enabled:", cfg.enabled)
        print("Ready:", cfg.is_ready)
        print("Provider:", cfg.provider)
        print("Model:", cfg.model)
        print("Base URL:", cfg.base_url)
        print("Max chars:", cfg.max_chars)
        print("API key:", f"configured (len={len(cfg.api_key)})" if cfg.api_key else "missing")
        return 0

    # action == "test"
    if not cfg.is_ready:
        raise RuntimeError(
            f"summarizer not ready (check {cfg.config_path}: ensure enabled=true and api_key is set)"
        )
    prompt_text = " ".join(args.text).strip() or "帮我排查登录态失效并重构鉴权中间件"
    ctx = {
        "project": args.project or Path.cwd().name,
        "latest_input": prompt_text,
    }
    t0 = time.monotonic()
    title = request_llm_summary(ctx, cfg)
    ms = round((time.monotonic() - t0) * 1000)
    print(f"Summary ({ms}ms): {title}")
    return 0


def _cmd_summarize_worker(args: argparse.Namespace) -> int:
    """Internal detached background worker for async LLM window title summarization."""
    try:
        title = execute_summary_job(Path(args.job_file))
        if title:
            SafeLogger().write("summarize", "-", "updated")
    except Exception as exc:
        SafeLogger().write("summarize", "-", f"error {type(exc).__name__}")
    return 0


def _cmd_tmux_event(args: argparse.Namespace) -> int:
    """Internal fail-open entrypoint called by managed tmux lifecycle hooks."""
    try:
        tmux = TmuxClient(args.socket)
        service = StatusService(
            tmux,
            allow_unknown_termtype=args.allow_unknown_termtype,
        )
        service.handle_tmux_hook_event(
            args.event,
            client_tty=args.client,
            pane_id=args.pane,
        )
    except Exception as exc:
        SafeLogger().write(f"tmux:{args.event}", "-", f"error {type(exc).__name__}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    logger = SafeLogger()
    print(f"tmux-ai-status: {__version__}")
    print("Python:", sys.version.split()[0])
    tmux_bin = shutil.which("tmux")
    print("tmux:", tmux_bin or "not found")
    inside = bool(os.environ.get("TMUX") and os.environ.get("TMUX_PANE"))
    print("Inside tmux:", inside)
    print(
        "Legacy AGY global hook:",
        "enabled; plugin will skip duplicate events" if legacy_enabled() else "absent or disabled",
    )
    print("Log:", logger.log_path)
    sum_cfg = load_summarizer_config()
    if sum_cfg.is_ready:
        print(
            f"Summarizer: ready ({sum_cfg.provider}/{sum_cfg.model}, max_chars={sum_cfg.max_chars}, "
            f"config={sum_cfg.config_path})"
        )
    else:
        reason = "disabled" if not sum_cfg.enabled else "missing api_key"
        print(f"Summarizer: inactive ({reason}, config={sum_cfg.config_path})")

    if inside and tmux_bin:
        try:
            tmux, pane_id = TmuxClient.from_env()
            ctx = tmux.get_pane_context(pane_id)
            print("Server instance:", ctx.server_instance)
            print(
                f"Source pane: {ctx.pane_id} ({ctx.pane_tty}) in "
                f"session {ctx.session_id}({ctx.session_name}) window {ctx.window_id}({ctx.window_name}) "
                f"active={ctx.window_active}"
            )
            print("Route mode:", resolve_route_mode(tmux))
            print("allow-passthrough:", tmux.get_allow_passthrough(pane_id))
            print("Managed tmux hooks:", len(list_installed_hooks(tmux)))
            print("Window indicators:", "enabled" if is_indicators_enabled(tmux) else "disabled")
            sessions = tmux.list_sessions_for_window(ctx.window_id)
            seen = set()
            client_lines = []
            for sid in sessions:
                for cl in tmux.list_clients_for_session(sid):
                    if cl.tty in seen:
                        continue
                    seen.add(cl.tty)
                    ok, reason = is_supported_direct_client(cl)
                    client_lines.append(
                        f"  - {cl.tty} session={cl.session_id}({cl.session_name}) "
                        f"termtype={cl.termtype!r} control={cl.control_mode} routeB={'ok' if ok else 'skip'}({reason})"
                    )
            print(f"Attached clients ({len(client_lines)}):")
            for line in client_lines:
                print(line)
        except TmuxError as exc:
            print("tmux inspection error:", exc)
    print("Run `tmux-ai-status test` inside tmux to confirm iTerm2 receives status updates.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tmux-ai-status",
        description="Multi-provider AI CLI task status manager for tmux and iTerm2.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="Inspect tmux, routing, hooks, and legacy configuration.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_status = sub.add_parser("status", help="Show recorded pane AI task states or summaries.")
    p_status.add_argument("--socket", help="Explicit tmux socket path.")
    p_status.add_argument("--session", help="Filter by tmux session id or name.")
    p_status.add_argument("--pane", help="Inspect a single pane id (e.g. %%8).")
    p_status.add_argument("--current", action="store_true", help="Inspect only current TMUX_PANE.")
    p_status.add_argument("--summary", action="store_true", help="Aggregate by session and window.")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON.")
    p_status.set_defaults(func=_cmd_status)

    p_test = sub.add_parser("test", help="Send a working -> done test sequence for a pane.")
    p_test.add_argument("--socket", help="Explicit tmux socket path.")
    p_test.add_argument("--pane", help="Target pane id (defaults to $TMUX_PANE).")
    p_test.add_argument("--delay", type=float, default=5.0, help="Seconds between working and done.")
    p_test.add_argument("--route", choices=("auto", "client-tty", "passthrough"))
    p_test.set_defaults(func=_cmd_test)

    p_clear = sub.add_parser("clear", help="Clear stored state and iTerm2 task record for a pane.")
    p_clear.add_argument("--socket", help="Explicit tmux socket path.")
    p_clear.add_argument("--pane", help="Target pane id (defaults to $TMUX_PANE).")
    p_clear.add_argument("--route", choices=("auto", "client-tty", "passthrough"))
    p_clear.set_defaults(func=_cmd_clear)

    p_ack = sub.add_parser("ack", help="Acknowledge unread done/error/waiting state while keeping diagnostics.")
    p_ack.add_argument("--socket", help="Explicit tmux socket path.")
    p_ack.add_argument("--pane", help="Target pane id (defaults to $TMUX_PANE if no scope given).")
    p_ack.add_argument("--window", help="Acknowledge all unread panes in window id (e.g. @2).")
    p_ack.add_argument("--session", help="Acknowledge all unread panes in session.")
    p_ack.add_argument("--route", choices=("auto", "client-tty", "passthrough"))
    p_ack.set_defaults(func=_cmd_ack)

    p_sync = sub.add_parser("sync", help="Delta-sync stored tmux state to attached clients.")
    p_sync.add_argument("--socket", help="Explicit tmux socket path.")
    p_sync.add_argument("--client", help="Restrict sync to a single client TTY.")
    p_sync.add_argument("--force", action="store_true", help="Re-emit desired state even if cached.")
    p_sync.set_defaults(func=_cmd_sync)

    p_gc = sub.add_parser("gc", help="Clean up cached iTerm2 entries for killed/exited panes.")
    p_gc.add_argument("--socket", help="Explicit tmux socket path.")
    p_gc.add_argument("--pane", help="Explicit exited pane id if known.")
    p_gc.set_defaults(func=_cmd_gc)

    p_hooks = sub.add_parser("hooks", help="Install, inspect, or uninstall managed tmux lifecycle hooks.")
    p_hooks.add_argument("action", choices=("install", "uninstall", "status"))
    p_hooks.add_argument("--socket", help="Explicit tmux socket path.")
    p_hooks.set_defaults(func=_cmd_hooks)

    p_ind = sub.add_parser("indicators", help="Enable, disable, or refresh tmux window status badges.")
    p_ind.add_argument("action", choices=("enable", "disable", "refresh"))
    p_ind.add_argument("--socket", help="Explicit tmux socket path.")
    p_ind.add_argument("--ascii", action="store_true", help="Use ASCII badge characters.")
    p_ind.set_defaults(func=_cmd_indicators)

    p_hook = sub.add_parser("hook", help="Process a provider lifecycle hook payload from stdin.")
    p_hook.add_argument("--provider", default="antigravity", help="Provider name (default: antigravity).")
    p_hook.add_argument("--route", choices=("auto", "client-tty", "passthrough"))
    p_hook.set_defaults(func=_cmd_hook)

    p_mig = sub.add_parser("legacy", help="Manage earlier standalone AGY global hook.")
    mig_group = p_mig.add_mutually_exclusive_group(required=True)
    mig_group.add_argument("--disable", action="store_true")
    mig_group.add_argument("--enable", action="store_true")
    p_mig.set_defaults(func=lambda a: (print(set_legacy_enabled(a.enable)), 0)[1])

    p_inst = sub.add_parser("install", help="Install managed tmux hooks, optional indicators, or a provider plugin.")
    p_inst.add_argument("--provider", help="Provider to install (supported: antigravity).")
    p_inst.add_argument("--indicators", action="store_true", help="Enable optional tmux window indicators.")
    p_inst.add_argument("--ascii", action="store_true", help="Use ASCII window badges.")
    p_inst.add_argument("--no-hooks", action="store_true", help="Skip installing managed tmux hooks.")
    p_inst.add_argument("--socket", help="Explicit tmux socket path.")
    p_inst.add_argument("--dry-run", action="store_true", help="Print actions without making changes.")
    p_inst.set_defaults(func=_cmd_install)

    p_uninst = sub.add_parser("uninstall", help="Precisely uninstall managed tmux hooks, indicators, or provider.")
    p_uninst.add_argument("--provider", help="Provider plugin to uninstall (supported: antigravity).")
    p_uninst.add_argument("--clear-state", action="store_true", help="Clear stored pane state options.")
    p_uninst.add_argument("--socket", help="Explicit tmux socket path.")
    p_uninst.add_argument("--dry-run", action="store_true", help="Print actions without making changes.")
    p_uninst.set_defaults(func=_cmd_uninstall)

    p_sum = sub.add_parser("summarizer", help="Manage optional DeepSeek/OpenAI window title summarizer.")
    sum_sub = p_sum.add_subparsers(dest="action", required=True)

    p_sum_init = sum_sub.add_parser("init", help="Create 0600 summarizer config template.")
    p_sum_init.add_argument("--config", help="Override summarizer config path.")
    p_sum_init.add_argument("--force", action="store_true", help="Overwrite existing config.")
    p_sum_init.set_defaults(func=_cmd_summarizer)

    p_sum_status = sum_sub.add_parser("status", help="Inspect summarizer configuration and readiness.")
    p_sum_status.add_argument("--config", help="Override summarizer config path.")
    p_sum_status.set_defaults(func=_cmd_summarizer)

    p_sum_test = sum_sub.add_parser("test", help="Test live LLM summarization with sample prompt text.")
    p_sum_test.add_argument("--config", help="Override summarizer config path.")
    p_sum_test.add_argument("--project", help="Project name context for test.")
    p_sum_test.add_argument("text", nargs="*", help="Sample prompt text.")
    p_sum_test.set_defaults(func=_cmd_summarizer)

    p_ev = sub.add_parser("_tmux-event", help=argparse.SUPPRESS)
    p_ev.add_argument("--event", required=True)
    p_ev.add_argument("--socket", required=True)
    p_ev.add_argument("--client", default="")
    p_ev.add_argument("--pane", default="")
    p_ev.add_argument("--allow-unknown-termtype", action="store_true")
    p_ev.set_defaults(func=_cmd_tmux_event)

    p_sw = sub.add_parser("_summarize-worker", help=argparse.SUPPRESS)
    p_sw.add_argument("--job-file", required=True)
    p_sw.set_defaults(func=_cmd_summarize_worker)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
