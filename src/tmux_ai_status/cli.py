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
from tmux_ai_status.core.aggregator import TITLE_MODES, render_window_badge
from tmux_ai_status.core.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_CONFIG_YAML_TEMPLATE,
    DEFAULT_DOTENV_TEMPLATE,
    DEFAULT_UNIFIED_CONFIG_PATH,
    detect_repo_root,
    load_effective_env,
    resolve_unified_config_path,
    update_yaml_section_bool,
    write_template_file,
)
from tmux_ai_status.core.notifier import (
    DEFAULT_TONES,
    NotifierConfig,
    TONE_PRESET_DESCRIPTIONS,
    VALID_MODES,
    VALID_TTS_PROVIDERS,
    VolcTTSConfig,
    execute_notify_job,
    format_speech_text,
    init_notifier_config,
    load_notifier_config,
    parse_tone_spec,
    play_notification,
    save_notifier_config,
)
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
from tmux_ai_status.providers.base import get_provider
from tmux_ai_status.providers.claude import (
    claude_bundle_dir, claude_hooks_status, detect_version, install_claude_hooks, uninstall_claude_hooks,
)
from tmux_ai_status.providers.codex import (
    codex_bundle_dir,
    codex_hooks_status,
    install_codex_hooks,
    uninstall_codex_hooks,
)
from tmux_ai_status.terminals.iterm2 import is_supported_direct_client
from tmux_ai_status.tmux.client import TmuxClient, TmuxError
from tmux_ai_status.tmux.hooks import install_hooks, list_installed_hooks, uninstall_hooks
from tmux_ai_status.tmux.status_line import (
    disable_window_indicators,
    enable_window_indicators,
    is_indicators_enabled,
    is_tmux_bell_silenced,
    restore_tmux_bell,
    silence_tmux_bell,
)
from tmux_ai_status.tmux.titles import SESSION_OPTION, configure_titles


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
                f"working={sess.working} background={sess.background} idle={sess.idle} unknown={sess.unknown}"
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
    provider_key = (getattr(args, "provider", None) or "antigravity").strip().lower()
    provider = get_provider(provider_key)
    provider_name, app_name = provider.name, provider.app
    service = StatusService(tmux, route_mode=args.route)
    print(f"测试中：向 Pane {pane_id} 发送 working ({app_name})，{args.delay} 秒后发送 done。", flush=True)
    _, rep1 = service.process_event(
        pane_id,
        StatusEvent(provider=provider_name, app=app_name, state=STATE_WORKING, event_name="TestWorking"),
    )
    print("working:", rep1.summary(), flush=True)
    time.sleep(args.delay)
    _, rep2 = service.process_event(
        pane_id,
        StatusEvent(provider=provider_name, app=app_name, state=STATE_DONE, event_name="TestDone"),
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
        service.refresh_displays(ascii_only=args.ascii)
        print("Window status indicators enabled (status-right untouched).")
    elif args.action == "disable":
        disable_window_indicators(tmux)
        print("Window status indicators disabled and cleared.")
    else:
        updated = service.refresh_displays(ascii_only=args.ascii)
        print(f"Refreshed {updated} windows.")
    return 0


def _cmd_titles(args: argparse.Namespace) -> int:
    tmux, _ = _client_from_args(args)
    panes = args.command == "pane-titles"
    if args.action != "refresh":
        configure_titles(tmux, args.action == "enable", panes=panes)
    if not panes and args.mode:
        tmux.set_global_option("@ai-status-title-mode", args.mode)
    if args.action != "disable":
        StatusService(tmux).refresh_displays()
    print(f"{args.command} {args.action} completed.")
    return 0


def _install_command_provider(provider: str, *, dry_run: bool = False) -> None:
    claude = provider == "claude"
    bundle_dir = claude_bundle_dir() if claude else codex_bundle_dir()
    entrypoint = bundle_dir / "entrypoint.py"
    if dry_run:
        print(f"[dry-run] build {provider.title()} bundle -> {bundle_dir}")
        print(f"[dry-run] register managed {provider} hooks -> {entrypoint}")
        return

    if bundle_dir.exists() and any(bundle_dir.iterdir()) and not (bundle_dir / "lib" / "tmux_ai_status").is_dir():
        raise ValueError(f"Refusing to replace an unrecognized bundle directory: {bundle_dir}")
    repo_root = Path(__file__).resolve().parents[2]
    build_script = repo_root / "scripts" / "build_provider_bundle.py"
    if build_script.exists():
        subprocess.run(
            [sys.executable, str(build_script), "--provider", provider, "--output", str(bundle_dir)],
            check=True,
        )
    else:
        # Fallback for pip-installed package layouts without repo scripts/.
        pkg_src = Path(__file__).resolve().parent
        if bundle_dir.exists():
            shutil.rmtree(bundle_dir)
        bundle_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            pkg_src,
            bundle_dir / "lib" / "tmux_ai_status",
            ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]", ".DS_Store"),
        )
        entrypoint.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))\n"
            "from tmux_ai_status.core.service import handle_hook_fail_open\n"
            "try:\n"
            "    payload = json.load(sys.stdin)\n"
            "except Exception:\n"
            "    payload = None\n"
            f"print(json.dumps(handle_hook_fail_open('{provider}', payload)))\n",
            encoding="utf-8",
        )
        entrypoint.chmod(0o755)

    if claude:
        version = detect_version()
        hooks_file, events, backup = install_claude_hooks(version=version)
        print(f"Installed Claude Code {version or '(baseline)'} hooks ({', '.join(events)}) in {hooks_file}")
        if backup:
            print(f"Backup of previous settings.json: {backup}")
        return
    hooks_file, events, backup = install_codex_hooks(entrypoint_path=entrypoint)
    print(f"Installed Codex CLI hooks ({', '.join(events)}) in: {hooks_file}")
    if backup:
        print(f"Backup of previous hooks.json: {backup}")
    print(
        "重要提示：Codex CLI 默认跳过尚未信任的新 Hook。请在 Codex CLI 中执行 `/hooks` 并信任/启用上述 Hook。"
    )


def _cmd_install(args: argparse.Namespace) -> int:
    if args.provider:
        provider_key = args.provider.strip().lower()
        if provider_key not in ("antigravity", "agy", "codex", "codex-cli", "claude", "claude-code", "all"):
            raise ValueError(
                f"unsupported provider: {args.provider!r} (supported: antigravity, codex, claude, all)"
            )
        if provider_key in ("antigravity", "agy", "all"):
            agy = shutil.which("agy")
            if not agy:
                if provider_key == "all":
                    print("Notice: agy CLI not found on PATH; skipping antigravity provider.")
                else:
                    raise RuntimeError("agy CLI not found on PATH")
            else:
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

        if provider_key in ("codex", "codex-cli", "all"):
            if provider_key == "all" and not shutil.which("codex"):
                print("Notice: codex CLI not found on PATH; skipping Codex CLI.")
            else:
                _install_command_provider("codex", dry_run=args.dry_run)
        if provider_key in ("claude", "claude-code", "all"):
            if provider_key == "all" and not shutil.which("claude"):
                print("Notice: claude CLI not found on PATH; skipping Claude Code.")
            else:
                _install_command_provider("claude", dry_run=args.dry_run)

    if not args.no_hooks:
        if args.dry_run:
            print("[dry-run] install managed tmux hooks (index 98)")
        else:
            tmux, _ = _client_from_args(args)
            installed = install_hooks(tmux)
            print(f"Installed {len(installed)} managed tmux hooks (index 98).")

    if args.indicators or args.session_title or args.pane_titles:
        if args.dry_run:
            print("[dry-run] enable requested tmux indicators and titles")
        else:
            tmux, _ = _client_from_args(args)
            if args.indicators:
                enable_window_indicators(tmux)
            if args.session_title:
                configure_titles(tmux, True)
            if args.pane_titles:
                configure_titles(tmux, True, panes=True)
            StatusService(tmux).refresh_displays(ascii_only=args.ascii)
            print("Enabled requested tmux indicators and titles (status-right untouched).")

    if legacy_enabled():
        print(
            "Notice: legacy global AGY hook 'iterm2-tmux-status' is still enabled; "
            "new plugin skips duplicate events until you run `tmux-ai-status legacy --disable`."
        )
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    if args.provider:
        provider_key = args.provider.strip().lower()
        if provider_key not in ("antigravity", "agy", "codex", "codex-cli", "claude", "claude-code", "all"):
            raise ValueError(
                f"unsupported provider: {args.provider!r} (supported: antigravity, codex, claude, all)"
            )
        if provider_key in ("antigravity", "agy", "all"):
            agy = shutil.which("agy")
            if args.dry_run:
                print("[dry-run] agy plugin uninstall tmux-ai-status-antigravity")
            elif agy:
                subprocess.run([agy, "plugin", "uninstall", "tmux-ai-status-antigravity"], check=False)
        if provider_key in ("codex", "codex-cli", "all"):
            if args.dry_run:
                print("[dry-run] remove managed tmux-ai-status hooks from ~/.codex/hooks.json and bundle")
            else:
                hooks_file, removed_count, backup = uninstall_codex_hooks()
                print(f"Removed {removed_count} managed Codex hook entries from: {hooks_file}")
                if backup:
                    print(f"Backup of previous hooks.json: {backup}")

        if provider_key in ("claude", "claude-code", "all"):
            if args.dry_run:
                print("[dry-run] remove managed Claude Code hooks and bundle")
            else:
                hooks_file, removed_count, backup = uninstall_claude_hooks()
                print(f"Removed {removed_count} managed Claude Code handlers from {hooks_file}")
                if backup:
                    print(f"Backup of previous settings.json: {backup}")

    if args.no_hooks:
        return 0
    if args.dry_run:
        print("[dry-run] uninstall managed tmux hooks (index 98) and disable window indicators")
        return 0

    tmux, _ = _client_from_args(args)
    removed = uninstall_hooks(tmux)
    configure_titles(tmux, False)
    configure_titles(tmux, False, panes=True)
    disable_window_indicators(tmux)
    if args.clear_state:
        service = StatusService(tmux)
        for pane_id in {r.pane_id for r in service.list_status()}:
            service.clear_pane(pane_id)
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


def _cmd_notify_worker(args: argparse.Namespace) -> int:
    """Internal detached background worker for async audio / TTS notifications."""
    context = {}
    try:
        outcome = execute_notify_job(Path(args.job_file), log_context=context)
    except Exception as exc:
        outcome = f"error {type(exc).__name__}"
    if outcome not in ("silent", "noop", "missing"):
        detail = context.get("detail", "")
        SafeLogger().write("notify", context.get("state", "-"), f"{detail} {outcome}".strip())
    return 0


def _parse_kv_pairs(items: Optional[List[str]], *, flag: str) -> List[tuple[str, str]]:
    pairs: List[tuple[str, str]] = []
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(f"invalid {flag} value {raw!r}: expected STATE=VALUE")
        k, v = raw.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if not k or not v:
            raise ValueError(f"invalid {flag} value {raw!r}: expected STATE=VALUE")
        pairs.append((k, v))
    return pairs


def _cmd_notifier(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else None

    if args.action == "tones":
        cfg = load_notifier_config(cfg_path)
        print("Built-in lightweight tone presets:")
        for name, desc in TONE_PRESET_DESCRIPTIONS.items():
            print(f"  {name:<8} {desc}")
        print("\nCurrent state tone mapping:")
        for st in ("done", "waiting", "error"):
            print(f"  {st:<8} {cfg.tones.get(st, DEFAULT_TONES.get(st, 'single'))}")
        print("\nCustom tone syntax: freq_hz:duration_ms,... (0:ms for pause, e.g. 880:55,0:25,1175:80)")
        return 0

    if args.action in ("on", "off"):
        cfg = load_notifier_config(cfg_path)
        want_on = args.action == "on"
        if cfg_path is None and cfg.config_path.suffix.lower() in (".yaml", ".yml") and not getattr(args, "mode", None):
            if update_yaml_section_bool(cfg.config_path, "notifier", "enabled", want_on):
                reloaded = load_notifier_config(cfg_path)
                state_label = "enabled" if reloaded.enabled else "disabled"
                print(f"Notifier {state_label}: {reloaded.config_path} (mode={reloaded.mode}, active={reloaded.is_active})")
                return 0
        mode = cfg.mode
        if want_on:
            if getattr(args, "mode", None):
                mode = args.mode.strip().lower()
            elif mode == "silent" and not cfg.state_modes and not cfg.foreground_mode:
                mode = "tone"
        updated = NotifierConfig(
            enabled=want_on,
            mode=mode,
            tts_provider=cfg.tts_provider,
            silence_bell=cfg.silence_bell,
            respect_system_mute=cfg.respect_system_mute,
            notify_states=cfg.notify_states,
            background_only=cfg.background_only,
            foreground_mode=cfg.foreground_mode,
            state_modes=cfg.state_modes,
            cooldown_seconds=cfg.cooldown_seconds,
            voice=cfg.voice,
            rate=cfg.rate,
            volume=cfg.volume,
            tones=cfg.tones,
            sounds=cfg.sounds,
            templates=cfg.templates,
            volc_tts=cfg.volc_tts,
            custom_command=cfg.custom_command,
            config_path=cfg.config_path,
        )
        path = save_notifier_config(updated, cfg_path)
        state_label = "enabled" if updated.enabled else "disabled"
        print(f"Notifier {state_label}: {path} (mode={updated.mode}, active={updated.is_active})")
        return 0

    if args.action == "init":
        path, created = init_notifier_config(
            cfg_path,
            force=args.force,
            mode=args.mode,
            tts_provider=args.tts_provider,
        )
        if created:
            print(f"Created notifier config (mode 0600): {path} (mode={args.mode}, tts_provider={args.tts_provider})")
            if args.tts_provider == "volc":
                print(
                    "Fill in `volc_tts.api_key` and `volc_tts.voice_id` in the 0600 config file "
                    "(or pass `--volc-api-key` / `--volc-voice` via `notifier set`)."
                )
        else:
            print(f"Notifier config already exists (not overwritten): {path}")
            print("Use `tmux-ai-status notifier set ...` to update or pass --force.")
        if os.environ.get("TMUX") or getattr(args, "socket", None):
            try:
                tmux, _ = _client_from_args(args)
                if silence_tmux_bell(tmux):
                    print("Silenced tmux terminal bell (bell-action none; previous value saved).")
            except TmuxError:
                pass
        return 0

    if args.action == "set":
        cfg = load_notifier_config(cfg_path)
        mode = args.mode.strip().lower() if args.mode else cfg.mode
        if mode not in VALID_MODES:
            raise ValueError(f"invalid mode: {mode!r}")
        tts_provider = args.tts_provider.strip().lower() if args.tts_provider else cfg.tts_provider
        if tts_provider not in VALID_TTS_PROVIDERS:
            raise ValueError(f"invalid tts_provider: {tts_provider!r}")
        if args.enabled is not None:
            enabled = args.enabled == "on"
        elif args.mode is not None:
            enabled = mode != "silent"
        else:
            enabled = cfg.enabled
        silence_bell = cfg.silence_bell if args.silence_bell is None else (args.silence_bell == "on")
        respect_system_mute = (
            cfg.respect_system_mute
            if args.respect_system_mute is None
            else (args.respect_system_mute == "on")
        )
        bg_only = cfg.background_only if args.background_only is None else (args.background_only == "on")

        foreground_mode = cfg.foreground_mode
        if args.foreground_mode is not None:
            fg = args.foreground_mode.strip().lower()
            foreground_mode = "" if fg == "inherit" else fg

        state_modes = dict(cfg.state_modes)
        for st, val in _parse_kv_pairs(args.state_mode, flag="--state-mode"):
            norm_val = val.lower()
            if norm_val in ("inherit", "default", "none"):
                state_modes.pop(st, None)
            elif norm_val in VALID_MODES:
                state_modes[st] = norm_val
            else:
                raise ValueError(f"invalid mode {val!r} in --state-mode (valid: inherit, {', '.join(VALID_MODES)})")

        tones = dict(cfg.tones)
        for st, spec in _parse_kv_pairs(args.tone, flag="--tone"):
            if not parse_tone_spec(spec):
                raise ValueError(
                    f"invalid tone spec {spec!r} for state {st!r} "
                    f"(presets: {', '.join(TONE_PRESET_DESCRIPTIONS)} or freq:ms,...)"
                )
            tones[st] = spec.lower()

        sounds = dict(cfg.sounds)
        for st, name in _parse_kv_pairs(args.sound, flag="--sound"):
            sounds[st] = name

        notify_states = cfg.notify_states
        if args.states:
            notify_states = tuple(s.strip().lower() for s in args.states.split(",") if s.strip())
        voice = args.voice if args.voice is not None else cfg.voice
        rate = args.rate if args.rate is not None else cfg.rate
        volume = args.volume if args.volume is not None else cfg.volume
        custom_cmd = args.custom_command if args.custom_command is not None else cfg.custom_command

        v = cfg.volc_tts
        volc_updated = VolcTTSConfig(
            api_key=args.volc_api_key.strip() if args.volc_api_key is not None else v.api_key,
            api_key_env=v.api_key_env,
            voice_id=args.volc_voice.strip() if args.volc_voice is not None else v.voice_id,
            voice_id_env=v.voice_id_env,
            model_id=args.volc_model.strip() if args.volc_model is not None else v.model_id,
            base_url=v.base_url,
            speed=max(0.5, min(2.0, args.volc_speed)) if args.volc_speed is not None else v.speed,
            volume=v.volume,
            pitch=v.pitch,
            timeout_seconds=v.timeout_seconds,
            fallback_to_say=v.fallback_to_say if args.volc_fallback is None else (args.volc_fallback == "on"),
            instructions=v.instructions,
        )

        updated = NotifierConfig(
            enabled=enabled,
            mode=mode,
            tts_provider=tts_provider,
            silence_bell=silence_bell,
            respect_system_mute=respect_system_mute,
            notify_states=notify_states,
            background_only=bg_only,
            foreground_mode=foreground_mode,
            state_modes=state_modes,
            cooldown_seconds=cfg.cooldown_seconds,
            voice=voice,
            rate=rate,
            volume=volume,
            tones=tones,
            sounds=sounds,
            templates=cfg.templates,
            volc_tts=volc_updated,
            custom_command=custom_cmd,
            config_path=cfg.config_path,
        )
        path = save_notifier_config(updated, cfg_path)
        print(f"Updated notifier config: {path}")
        print(
            f"  mode={updated.mode} tts_provider={updated.tts_provider} enabled={updated.enabled} "
            f"states={','.join(updated.notify_states)} background_only={updated.background_only}"
            f"{f' foreground_mode={updated.foreground_mode}' if updated.foreground_mode else ''}"
        )
        if updated.state_modes:
            sm = ", ".join(f"{k}={v}" for k, v in sorted(updated.state_modes.items()))
            print(f"  state_modes: {sm}")
        if updated.tts_provider == "volc":
            print(
                f"  volc_tts: ready={updated.volc_tts.is_ready} model={updated.volc_tts.model_id} "
                f"voice_id={updated.volc_tts.voice_id or '(unset)'} "
                f"api_key={'configured' if updated.volc_tts.api_key else 'missing'} "
                f"speed={updated.volc_tts.speed} fallback_to_say={updated.volc_tts.fallback_to_say}"
            )
        if os.environ.get("TMUX") or getattr(args, "socket", None):
            try:
                tmux, _ = _client_from_args(args)
                if updated.silence_bell:
                    silence_tmux_bell(tmux)
                    print("  tmux bell-action: none (silenced)")
                else:
                    restore_tmux_bell(tmux)
                    print("  tmux bell-action: restored")
            except TmuxError:
                pass
        return 0

    cfg = load_notifier_config(cfg_path)
    if args.action == "status":
        print("Config path:", cfg.config_path)
        print("Exists:", cfg.config_path.exists())
        print("Enabled:", cfg.enabled)
        print("Active:", cfg.is_active)
        print("Mode:", cfg.mode)
        print("Foreground mode:", cfg.foreground_mode or ("silent (background_only)" if cfg.background_only else "inherit"))
        if cfg.state_modes:
            print("State modes:", ", ".join(f"{k}={v}" for k, v in sorted(cfg.state_modes.items())))
        else:
            print("State modes: (inherit global mode)")
        print("Tones:", ", ".join(f"{k}={v}" for k, v in sorted(cfg.tones.items())))
        print("Sounds:", ", ".join(f"{k}={v}" for k, v in sorted(cfg.sounds.items())))
        print("TTS provider:", cfg.tts_provider)
        print("Silence tmux bell:", cfg.silence_bell)
        print("Respect system mute:", cfg.respect_system_mute)
        print("Notify states:", ", ".join(cfg.notify_states))
        print("Background only:", cfg.background_only)
        print("macOS say voice:", f"{cfg.voice} (rate={cfg.rate})")
        print("Volume:", cfg.volume)
        print("Cooldown (s):", cfg.cooldown_seconds)
        v = cfg.volc_tts
        print("Volc TTS ready:", v.is_ready)
        print("Volc model:", v.model_id)
        print("Volc voice_id:", v.voice_id or "(missing)")
        print("Volc API key:", f"configured (len={len(v.api_key)})" if v.api_key else "missing")
        print("Volc speed:", v.speed)
        print("Volc fallback_to_say:", v.fallback_to_say)
        if cfg.custom_command:
            print("Custom command:", cfg.custom_command)
        return 0

    # action == "test"
    sess = args.session or Path.cwd().name
    win = args.window or "示例任务"
    prov = args.provider or "codex"
    explicit_mode = getattr(args, "mode", None)
    if not explicit_mode and not cfg.is_active:
        print(f"Notifier is currently inactive (mode={cfg.mode}, enabled={cfg.enabled}).")
        print("Run `tmux-ai-status notifier on` or pass `--mode tone` / `--mode tts` to preview.")
        return 0

    states_to_test = ("done", "waiting", "error") if args.state == "all" else (args.state,)
    for idx, state in enumerate(states_to_test):
        effective = explicit_mode or cfg.resolve_mode(state)
        speech = format_speech_text(
            state=state,
            session_name=sess,
            window_name=win,
            provider=prov,
            config=cfg,
        )
        print(f"Testing notifier [{state}] ({effective}): {speech}", flush=True)
        outcome = play_notification(
            state=state,
            session_name=sess,
            window_name=win,
            provider=prov,
            config=cfg,
            mode_override=effective,
        )
        print(f"Outcome: {outcome}", flush=True)
        if idx + 1 < len(states_to_test):
            time.sleep(0.35)
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    if args.action == "init":
        repo_root = detect_repo_root()
        default_yaml = (repo_root / "config.yaml") if (args.local and repo_root is not None) else (
            Path("config.yaml") if args.local else DEFAULT_UNIFIED_CONFIG_PATH
        )
        yaml_target = Path(args.path).expanduser() if args.path else default_yaml
        env_target = Path(args.env_path).expanduser() if args.env_path else (yaml_target.parent / ".env")

        p_yaml, created_yaml = write_template_file(
            yaml_target, DEFAULT_CONFIG_YAML_TEMPLATE, force=args.force, mode=0o644
        )
        p_env, created_env = write_template_file(
            env_target, DEFAULT_DOTENV_TEMPLATE, force=args.force, mode=0o600
        )
        print(f"YAML config: {p_yaml} ({'created' if created_yaml else 'already exists; pass --force to overwrite'})")
        print(f"Dotenv file: {p_env} ({'created (mode 0600)' if created_env else 'already exists'})")
        if args.local or args.path:
            print("Tip: run `tmux-ai-status config link` to symlink into ~/.config/tmux-ai-status/ for installed bundles.")
        return 0

    if args.action == "link":
        repo_root = detect_repo_root()
        src_yaml = Path(args.path).expanduser() if args.path else (
            (repo_root / "config.yaml") if repo_root is not None else Path("config.yaml")
        )
        src_yaml = src_yaml.resolve()
        if not src_yaml.is_file():
            raise FileNotFoundError(f"source config not found: {src_yaml} (run `tmux-ai-status config init --local` first)")
        DEFAULT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(DEFAULT_CONFIG_DIR, 0o700)
        except OSError:
            pass
        dest_yaml = DEFAULT_CONFIG_DIR / "config.yaml"
        if dest_yaml.is_symlink() or dest_yaml.exists():
            if dest_yaml.is_symlink() or args.force:
                dest_yaml.unlink()
            else:
                raise FileExistsError(f"{dest_yaml} already exists (pass --force to replace with symlink)")
        dest_yaml.symlink_to(src_yaml)
        print(f"Linked {dest_yaml} -> {src_yaml}")

        src_env = src_yaml.parent / ".env"
        if src_env.is_file():
            dest_env = DEFAULT_CONFIG_DIR / ".env"
            if dest_env.is_symlink() or (dest_env.exists() and args.force):
                dest_env.unlink()
            if not dest_env.exists():
                dest_env.symlink_to(src_env)
                print(f"Linked {dest_env} -> {src_env}")
        return 0

    # action == "status"
    unified = resolve_unified_config_path()
    _, env_files = load_effective_env(config_path=unified)
    noti = load_notifier_config()
    summ = load_summarizer_config()
    print("Unified config.yaml:", unified if unified else "(none; using legacy ~/.config/tmux-ai-status/*.json)")
    print("Loaded .env files:", ", ".join(str(p) for p in env_files) if env_files else "(none)")
    print(f"Notifier: enabled={noti.enabled} active={noti.is_active} mode={noti.mode} source={noti.config_path}")
    print(f"Summarizer: enabled={summ.enabled} ready={summ.is_ready} provider={summ.provider} source={summ.config_path}")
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


def _detect_tmux_socket(explicit_socket: Optional[str], tmux_bin: Optional[str]) -> Optional[str]:
    if explicit_socket:
        return explicit_socket
    env_sock = os.environ.get("TMUX_AI_STATUS_SOCKET", "").strip()
    if env_sock:
        return env_sock
    if not tmux_bin:
        return None
    try:
        res = subprocess.run(
            [tmux_bin, "display-message", "-p", "#{socket_path}"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return None
    sock = res.stdout.strip()
    return sock if res.returncode == 0 and sock.startswith("/") else None


def _cmd_doctor(args: argparse.Namespace) -> int:
    logger = SafeLogger()
    print(f"tmux-ai-status: {__version__}")
    print("Python:", sys.version.split()[0])
    cli_bin = shutil.which("tmux-ai-status")
    print("CLI:", cli_bin or "not found on PATH (run ./scripts/install.sh to install ~/.local/bin/tmux-ai-status)")
    tmux_bin = shutil.which("tmux")
    print("tmux:", tmux_bin or "not found")
    inside = bool(os.environ.get("TMUX") and os.environ.get("TMUX_PANE"))
    print("Inside tmux:", inside)
    print(
        "Legacy AGY global hook:",
        "enabled; plugin will skip duplicate events" if legacy_enabled() else "absent or disabled",
    )
    codex_status = codex_hooks_status()
    if codex_status["installed"]:
        print(
            f"Codex CLI hooks: installed ({', '.join(codex_status['installed_events'])}) in {codex_status['path']}"
        )
    else:
        print(f"Codex CLI hooks: not installed ({codex_status['path']})")
    claude = claude_hooks_status()
    events = ", ".join(claude["installed_events"]) or "not installed"
    print(f"Claude Code hooks: {events} ({claude['path']})")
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
    noti_cfg = load_notifier_config()
    if noti_cfg.is_active:
        tts_desc = (
            f"volc(ready={noti_cfg.volc_tts.is_ready}, voice={noti_cfg.volc_tts.voice_id or 'unset'})"
            if noti_cfg.tts_provider == "volc"
            else f"say({noti_cfg.voice})"
        )
        extras = []
        if noti_cfg.foreground_mode:
            extras.append(f"fg={noti_cfg.foreground_mode}")
        if noti_cfg.state_modes:
            extras.append("state_modes=" + ",".join(f"{k}:{v}" for k, v in sorted(noti_cfg.state_modes.items())))
        extra_str = (", " + ", ".join(extras)) if extras else ""
        print(
            f"Notifier: active (mode={noti_cfg.mode}{extra_str}, tts={tts_desc}, "
            f"states={','.join(noti_cfg.notify_states)}, config={noti_cfg.config_path})"
        )
    else:
        print(f"Notifier: silent/inactive (enabled={noti_cfg.enabled}, mode={noti_cfg.mode}, config={noti_cfg.config_path})")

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
            print("Session titles:", "enabled" if SESSION_OPTION in (tmux.get_global_option("set-titles-string") or "") else "disabled")
            print("Window indicators:", "enabled" if is_indicators_enabled(tmux) else "disabled")
            print("tmux bell-action silenced:", "yes (none)" if is_tmux_bell_silenced(tmux) else "no")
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
    elif tmux_bin:
        detected_socket = _detect_tmux_socket(getattr(args, "socket", None), tmux_bin)
        if detected_socket:
            try:
                tmux = TmuxClient(detected_socket)
                print("Tmux socket:", detected_socket)
                print("Server instance:", tmux.get_server_instance())
                print("Route mode:", resolve_route_mode(tmux))
                print("Managed tmux hooks:", len(list_installed_hooks(tmux)))
                print("Session titles:", "enabled" if SESSION_OPTION in (tmux.get_global_option("set-titles-string") or "") else "disabled")
                print("Window indicators:", "enabled" if is_indicators_enabled(tmux) else "disabled")
                print("tmux bell-action silenced:", "yes (none)" if is_tmux_bell_silenced(tmux) else "no")
                clients = tmux.list_all_clients()
                print(f"Attached clients ({len(clients)}):")
                for cl in clients:
                    ok, reason = is_supported_direct_client(cl)
                    print(
                        f"  - {cl.tty} session={cl.session_id}({cl.session_name}) "
                        f"termtype={cl.termtype!r} control={cl.control_mode} routeB={'ok' if ok else 'skip'}({reason})"
                    )
            except TmuxError as exc:
                print("tmux inspection error:", exc)

    if cli_bin:
        print("Run `tmux-ai-status test` inside tmux to confirm iTerm2 receives status updates.")
    else:
        src_dir = Path(__file__).resolve().parents[1]
        print(
            f"Run `PYTHONPATH={src_dir} python3 -m tmux_ai_status.cli test` inside tmux "
            "(or add ~/.local/bin to PATH) to confirm iTerm2 receives status updates."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tmux-ai-status",
        description="Multi-provider AI CLI task status manager for tmux and iTerm2.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="Inspect tmux, routing, hooks, and legacy configuration.")
    p_doctor.add_argument("--socket", help="Explicit tmux socket path (used when outside tmux).")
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
    p_test.add_argument("--provider", default="antigravity", help="Provider label for test (antigravity|codex|claude).")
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

    for command in ("titles", "pane-titles"):
        title = sub.add_parser(command, help="Manage tmux session titles or pane border labels.")
        title.add_argument("action", choices=("enable", "disable", "refresh"))
        title.add_argument("--socket", help="Explicit tmux socket path.")
        if command == "titles":
            title.add_argument("--mode", choices=TITLE_MODES)
        title.set_defaults(func=_cmd_titles)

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
    p_inst.add_argument("--provider", help="Provider to install (supported: antigravity, codex, claude, all).")
    p_inst.add_argument("--indicators", action="store_true", help="Enable optional tmux window indicators.")
    p_inst.add_argument("--session-title", action="store_true", help="Add aggregate status to terminal titles.")
    p_inst.add_argument("--pane-titles", action="store_true", help="Show provider and status in pane borders.")
    p_inst.add_argument("--ascii", action="store_true", help="Use ASCII window badges.")
    p_inst.add_argument("--no-hooks", action="store_true", help="Skip installing managed tmux hooks.")
    p_inst.add_argument("--socket", help="Explicit tmux socket path.")
    p_inst.add_argument("--dry-run", action="store_true", help="Print actions without making changes.")
    p_inst.set_defaults(func=_cmd_install)

    p_uninst = sub.add_parser("uninstall", help="Precisely uninstall managed tmux hooks, indicators, or provider.")
    p_uninst.add_argument("--provider", help="Provider plugin to uninstall (supported: antigravity, codex, claude, all).")
    p_uninst.add_argument("--no-hooks", action="store_true", help="Only remove the specified provider.")
    p_uninst.add_argument("--clear-state", action="store_true", help="Clear stored pane state options.")
    p_uninst.add_argument("--socket", help="Explicit tmux socket path.")
    p_uninst.add_argument("--dry-run", action="store_true", help="Print actions without making changes.")
    p_uninst.set_defaults(func=_cmd_uninstall)

    p_cfg = sub.add_parser("config", help="Manage unified config.yaml and .env secrets.")
    cfg_sub = p_cfg.add_subparsers(dest="action", required=True)

    p_cfg_init = cfg_sub.add_parser("init", help="Create commented config.yaml and 0600 .env templates.")
    p_cfg_init.add_argument("--local", action="store_true", help="Create config.yaml and .env in project root instead of ~/.config.")
    p_cfg_init.add_argument("--path", help="Explicit destination path for config.yaml.")
    p_cfg_init.add_argument("--env-path", help="Explicit destination path for .env.")
    p_cfg_init.add_argument("--force", action="store_true", help="Overwrite existing files.")
    p_cfg_init.set_defaults(func=_cmd_config)

    p_cfg_link = cfg_sub.add_parser("link", help="Symlink local config.yaml (and .env) into ~/.config/tmux-ai-status/.")
    p_cfg_link.add_argument("--path", help="Source config.yaml path (default: project root config.yaml).")
    p_cfg_link.add_argument("--force", action="store_true", help="Replace existing non-symlink file in ~/.config.")
    p_cfg_link.set_defaults(func=_cmd_config)

    p_cfg_status = cfg_sub.add_parser("status", help="Inspect active unified YAML, .env files, and resolved settings.")
    p_cfg_status.set_defaults(func=_cmd_config)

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

    p_noti = sub.add_parser("notifier", help="Manage plugin-integrated bell suppression, audio cues, and TTS.")
    noti_sub = p_noti.add_subparsers(dest="action", required=True)

    p_noti_init = noti_sub.add_parser("init", help="Create 0600 notifier config and silence raw tmux bell.")
    p_noti_init.add_argument("--config", help="Override notifier config path.")
    p_noti_init.add_argument("--socket", help="Explicit tmux socket path.")
    p_noti_init.add_argument("--mode", choices=VALID_MODES, default="tts", help="Initial mode (default: tts).")
    p_noti_init.add_argument("--tts-provider", choices=VALID_TTS_PROVIDERS, default="say", help="TTS backend (say|volc).")
    p_noti_init.add_argument("--force", action="store_true", help="Overwrite existing config.")
    p_noti_init.set_defaults(func=_cmd_notifier)

    p_noti_status = noti_sub.add_parser("status", help="Inspect notifier configuration.")
    p_noti_status.add_argument("--config", help="Override notifier config path.")
    p_noti_status.set_defaults(func=_cmd_notifier)

    p_noti_on = noti_sub.add_parser("on", help="Quickly enable audio/TTS notifications (keeping saved settings).")
    p_noti_on.add_argument("--config", help="Override notifier config path.")
    p_noti_on.add_argument("--mode", choices=VALID_MODES, help="Optionally switch mode when enabling.")
    p_noti_on.set_defaults(func=_cmd_notifier)

    p_noti_off = noti_sub.add_parser("off", help="Quickly mute all audio/TTS notifications (keeping saved settings).")
    p_noti_off.add_argument("--config", help="Override notifier config path.")
    p_noti_off.set_defaults(func=_cmd_notifier)

    p_noti_tones = noti_sub.add_parser("tones", help="List built-in lightweight beep/tone presets and mappings.")
    p_noti_tones.add_argument("--config", help="Override notifier config path.")
    p_noti_tones.set_defaults(func=_cmd_notifier)

    p_noti_set = noti_sub.add_parser("set", help="Update notifier mode, tones, TTS backend, bell suppression, or filters.")
    p_noti_set.add_argument("--config", help="Override notifier config path.")
    p_noti_set.add_argument("--socket", help="Explicit tmux socket path.")
    p_noti_set.add_argument("--mode", choices=VALID_MODES, help="Notification mode.")
    p_noti_set.add_argument("--tts-provider", choices=VALID_TTS_PROVIDERS, help="TTS backend (say|volc).")
    p_noti_set.add_argument("--enabled", choices=("on", "off"), help="Enable or disable audio/TTS.")
    p_noti_set.add_argument("--silence-bell", choices=("on", "off"), help="Silence raw tmux terminal bell.")
    p_noti_set.add_argument(
        "--respect-system-mute",
        choices=("on", "off"),
        help="Skip TTS and local audio playback when macOS system audio is muted (default: on).",
    )
    p_noti_set.add_argument("--background-only", choices=("on", "off"), help="Only announce background windows.")
    p_noti_set.add_argument(
        "--foreground-mode",
        choices=("inherit", *VALID_MODES),
        help="Override mode when window is active (e.g. silent, tone, inherit).",
    )
    p_noti_set.add_argument(
        "--state-mode",
        action="append",
        metavar="STATE=MODE",
        help="Per-state mode override, repeatable (e.g. done=tone, error=tts, done=inherit).",
    )
    p_noti_set.add_argument(
        "--tone",
        action="append",
        metavar="STATE=SPEC",
        help="Lightweight tone preset or freq:ms spec per state, repeatable (e.g. done=rise).",
    )
    p_noti_set.add_argument(
        "--sound",
        action="append",
        metavar="STATE=NAME",
        help="macOS system sound name or audio path per state, repeatable (e.g. done=Glass).",
    )
    p_noti_set.add_argument("--states", help="Comma-separated states to announce (e.g. done,waiting,error).")
    p_noti_set.add_argument("--voice", help="macOS `say` voice name (e.g. Tingting, Meijia).")
    p_noti_set.add_argument("--rate", type=int, help="macOS `say` speech rate in wpm (default: 210).")
    p_noti_set.add_argument("--volume", type=float, help="Playback volume 0.0-1.0 (default: 0.6).")
    p_noti_set.add_argument("--volc-voice", help="Volcengine Seed-TTS 3.0 voice_id / speaker.")
    p_noti_set.add_argument("--volc-api-key", help="Volcengine Seed-TTS 3.0 X-Api-Key (stored in 0600 config).")
    p_noti_set.add_argument("--volc-model", help="Volcengine model_id (default: doubao-seed-tts-3.0).")
    p_noti_set.add_argument("--volc-speed", type=float, help="Volcengine speed multiplier 0.5-2.0 (default: 1.0).")
    p_noti_set.add_argument("--volc-fallback", choices=("on", "off"), help="Fallback to macOS `say` if Volc TTS fails.")
    p_noti_set.add_argument("--custom-command", help="Custom TTS command receiving JSON on stdin.")
    p_noti_set.set_defaults(func=_cmd_notifier)

    p_noti_test = noti_sub.add_parser("test", help="Preview the configured audio/TTS notification.")
    p_noti_test.add_argument("state", nargs="?", default="done", choices=("done", "waiting", "error", "all"))
    p_noti_test.add_argument("--config", help="Override notifier config path.")
    p_noti_test.add_argument("--mode", choices=VALID_MODES, help="Preview a specific mode without changing config.")
    p_noti_test.add_argument("--session", help="Sample session name.")
    p_noti_test.add_argument("--window", help="Sample window/task name.")
    p_noti_test.add_argument("--provider", default="codex", help="Sample provider name.")
    p_noti_test.set_defaults(func=_cmd_notifier)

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

    p_nw = sub.add_parser("_notify-worker", help=argparse.SUPPRESS)
    p_nw.add_argument("--job-file", required=True)
    p_nw.set_defaults(func=_cmd_notify_worker)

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
