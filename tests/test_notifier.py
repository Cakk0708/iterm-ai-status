"""Unit tests for plugin-managed bell suppression, audio cues, and TTS notifier."""
from __future__ import annotations

import base64
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tmux_ai_status.cli import main
from tmux_ai_status.core.notifier import (
    NotifierConfig,
    TONE_PRESETS,
    VolcTTSConfig,
    ensure_tone_wav,
    execute_notify_job,
    format_speech_text,
    init_notifier_config,
    is_system_muted,
    load_notifier_config,
    notification_source,
    parse_macos_volume_settings,
    parse_tone_spec,
    play_notification,
    save_notifier_config,
    synthesize_tone_wav,
    synthesize_volc_tts,
)
from tmux_ai_status.core.service import SafeLogger, StatusService
from tmux_ai_status.core.state_store import TmuxPaneStateStore
from tmux_ai_status.models import (
    STATE_DONE, STATE_ERROR, STATE_IDLE, STATE_WAITING, STATE_WORKING,
    DeliveryReport, PaneContext, StatusEvent,
)
from tmux_ai_status.tmux.status_line import (
    PREV_BELL_ACTION_OPTION,
    restore_tmux_bell,
    silence_tmux_bell,
)


class NotifierUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        # Keep unit tests deterministic even if the host Mac is currently muted.
        patcher = mock.patch("tmux_ai_status.core.notifier.is_system_muted", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_init_and_load_config_with_0600_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "notifier.json"
            path, created = init_notifier_config(cfg_path, mode="tts")
            self.assertTrue(created)
            self.assertEqual(path, cfg_path)
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

            cfg = load_notifier_config(cfg_path)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.is_active)
            self.assertEqual(cfg.mode, "tts")
            self.assertTrue(cfg.silence_bell)
            self.assertEqual(cfg.notify_states, (STATE_DONE, STATE_WAITING, STATE_ERROR))

            # Second init without force does not overwrite.
            _, created2 = init_notifier_config(cfg_path, mode="silent")
            self.assertFalse(created2)
            self.assertEqual(load_notifier_config(cfg_path).mode, "tts")

    def test_should_notify_respects_states_mode_and_background_only(self) -> None:
        cfg = NotifierConfig(enabled=True, mode="tts", background_only=True)
        self.assertTrue(cfg.should_notify(STATE_DONE, window_active=False))
        self.assertTrue(cfg.should_notify(STATE_WAITING, window_active=False))
        self.assertTrue(cfg.should_notify(STATE_ERROR, window_active=False))
        self.assertFalse(cfg.should_notify(STATE_WORKING, window_active=False))
        self.assertFalse(cfg.should_notify(STATE_IDLE, window_active=False))
        self.assertFalse(cfg.should_notify(STATE_DONE, window_active=True))

        silent_cfg = NotifierConfig(enabled=True, mode="silent")
        self.assertFalse(silent_cfg.should_notify(STATE_DONE, window_active=False))

    def test_format_speech_text_handles_named_and_generic_windows(self) -> None:
        cfg = NotifierConfig(enabled=True, mode="tts")
        self.assertEqual(
            format_speech_text(
                state=STATE_DONE,
                session_name="sensepad",
                window_name="手柄标识改造",
                provider="agy",
                config=cfg,
            ),
            "sensepad 的 手柄标识改造 任务已完成",
        )
        self.assertEqual(
            format_speech_text(
                state=STATE_WAITING,
                session_name="iterm-ai-status",
                window_name="zsh",
                provider="codex",
                config=cfg,
            ),
            "iterm-ai-status 的 codex 等待确认",
        )
        self.assertEqual(
            format_speech_text(
                state=STATE_ERROR,
                session_name="backend",
                window_name="登录鉴权",
                provider="codex",
                config=cfg,
            ),
            "backend 的 登录鉴权 执行出错",
        )

    def test_play_notification_invokes_say_afplay_and_custom_safely(self) -> None:
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))

        def fake_which(name):
            return f"/usr/bin/{name}"

        # TTS mode
        cfg_tts = NotifierConfig(enabled=True, mode="tts", voice="Tingting", rate=210)
        res = play_notification(
            state=STATE_DONE,
            session_name="demo",
            window_name="修复路由",
            provider="codex",
            config=cfg_tts,
            run_fn=fake_run,
            which_fn=fake_which,
        )
        self.assertEqual(res, "tts(say:Tingting)")
        self.assertEqual(
            calls[-1][0],
            ["/usr/bin/say", "-v", "Tingting", "-r", "210", "demo 的 修复路由 任务已完成"],
        )

        # Custom mode passes JSON on stdin (no shell injection).
        cfg_custom = NotifierConfig(enabled=True, mode="custom", custom_command="my-tts --fast")
        res2 = play_notification(
            state=STATE_WAITING,
            session_name="demo",
            window_name="重构鉴权",
            provider="codex",
            config=cfg_custom,
            pane_id="%27",
            run_fn=fake_run,
            which_fn=fake_which,
        )
        self.assertEqual(res2, "custom")
        cmd2, kw2 = calls[-1]
        self.assertEqual(cmd2, ["my-tts", "--fast"])
        payload = json.loads(kw2["input"])
        self.assertEqual(payload["pane_id"], "%27")
        self.assertEqual(payload["text"], "demo 的 重构鉴权 等待确认")

    def test_notification_logs_correlate_with_hook_without_logging_speech(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = init_notifier_config(root / "notifier.json", mode="tts")
            log = root / "status.log"
            tmux = mock.Mock(socket_path=str(root / "socket"))
            tmux.get_pane_context.return_value = PaneContext(
                tmux.socket_path, "server", "$0", "private-session", "@1", "private-title",
                False, "%27", "/dev/tty0",
            )
            tmux.get_pane_option.return_value = None
            router = mock.Mock()
            router.route_record.return_value = DeliveryReport(True, True, "auto")
            service = StatusService(
                tmux, store=TmuxPaneStateStore(tmux, lock_dir=root), router=router,
                logger=SafeLogger(log), notifier_config_path=cfg,
                summarizer_config_path=root / "no-summary.json", route_mode="auto",
            )
            with mock.patch.object(service, "refresh_displays"), mock.patch("subprocess.Popen") as popen:
                record, _ = service.process_event("%27", StatusEvent("antigravity", "agy", STATE_DONE, "Stop"))
            popen.assert_called_once()
            argv = popen.call_args.args[0]
            self.assertEqual(popen.call_args.kwargs["env"]["TMUX_AI_STATUS_LOG"], str(log))
            with mock.patch.dict(os.environ, {"TMUX_AI_STATUS_LOG": str(log)}), \
                    mock.patch("tmux_ai_status.core.notifier.play_notification", return_value="tts(mock)") as play:
                self.assertEqual(main(argv[argv.index("_notify-worker"):]), 0)
                self.assertEqual(play.call_args.kwargs["provider"], "agy")
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("notify=queued", lines[0])
            self.assertIn("notify done", lines[1])
            self.assertIn("tts(mock)", lines[1])
            for line in lines:
                self.assertIn("pane=%27", line)
                self.assertIn(f"provider=antigravity run_id={record.run_id}", line)
                self.assertNotIn("private-", line)
            self.assertEqual(notification_source("unsafe\ntext", "private-input"), "provider=- run_id=-")

    def test_execute_notify_job_deletes_job_file_and_enforces_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "notifier.json"
            save_notifier_config(
                NotifierConfig(enabled=True, mode="tts", cooldown_seconds=30.0, config_path=cfg_path),
                cfg_path,
            )

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)

            def make_job(name: str) -> Path:
                p = tmp_dir / name
                p.write_text(
                    json.dumps(
                        {
                            "pane_id": "%27",
                            "state": STATE_DONE,
                            "session_name": "proj",
                            "window_name": "测试任务",
                            "provider": "codex",
                            "config_path": str(cfg_path),
                            "work_dir": str(tmp_dir),
                        }
                    ),
                    encoding="utf-8",
                )
                return p

            j1 = make_job("job1.json")
            out1 = execute_notify_job(j1, run_fn=fake_run, which_fn=lambda n: f"/usr/bin/{n}")
            self.assertFalse(j1.exists())
            self.assertEqual(out1, "tts(say:Tingting)")
            self.assertEqual(len(calls), 1)

            # Second identical pane+state within cooldown is suppressed.
            j2 = make_job("job2.json")
            out2 = execute_notify_job(j2, run_fn=fake_run, which_fn=lambda n: f"/usr/bin/{n}")
            self.assertFalse(j2.exists())
            self.assertEqual(out2, "cooldown")
            self.assertEqual(len(calls), 1)

    def test_volc_tts_streaming_cache_and_fallback(self) -> None:
        captured_reqs = []

        class FakeResp:
            def __init__(self, lines):
                self._lines = lines

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(self._lines)

        def fake_urlopen(req, timeout=None):
            captured_reqs.append(req)
            audio1 = base64.b64encode(b"ID3fake-mp3-").decode("ascii")
            audio2 = base64.b64encode(b"payload").decode("ascii")
            lines = [
                (json.dumps({"event": "ready", "session_id": "s1"}) + "\n").encode("utf-8"),
                (json.dumps({"event": "audio", "audio": audio1}) + "\n").encode("utf-8"),
                (json.dumps({"event": "audio", "audio": audio2}) + "\n").encode("utf-8"),
                (json.dumps({"event": "final", "reason": "completed"}) + "\n").encode("utf-8"),
            ]
            return FakeResp(lines)

        volc_cfg = VolcTTSConfig(
            api_key="test-volc-key",
            voice_id="zh_female_test_voice",
            speed=1.1,
            fallback_to_say=True,
        )
        raw = synthesize_volc_tts("测试播报", volc_cfg, instruction="轻松自然", urlopen_fn=fake_urlopen)
        self.assertEqual(raw, b"ID3fake-mp3-payload")
        self.assertEqual(
            captured_reqs[0].full_url,
            "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/zh_female_test_voice/streaming",
        )
        self.assertEqual(captured_reqs[0].get_header("X-api-key"), "test-volc-key")
        body = json.loads(captured_reqs[0].data.decode("utf-8"))
        self.assertEqual(body["model_id"], "doubao-seed-tts-3.0")
        self.assertEqual(body["voice_settings"]["instructions"], ["轻松自然"])

        # Play twice: first hits Volc API, second hits local MP3 cache without network call.
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            run_calls = []
            cfg = NotifierConfig(enabled=True, mode="tts", tts_provider="volc", volc_tts=volc_cfg)
            out1 = play_notification(
                state=STATE_DONE,
                session_name="sensepad",
                window_name="手柄改造",
                provider="codex",
                config=cfg,
                cache_dir=cache_dir,
                run_fn=lambda cmd, **kw: run_calls.append(cmd),
                which_fn=lambda n: f"/usr/bin/{n}",
                urlopen_fn=fake_urlopen,
            )
            self.assertEqual(out1, "tts(volc:live)")
            self.assertEqual(len(captured_reqs), 2)
            self.assertEqual(run_calls[-1][0], "/usr/bin/afplay")

            out2 = play_notification(
                state=STATE_DONE,
                session_name="sensepad",
                window_name="手柄改造",
                provider="codex",
                config=cfg,
                cache_dir=cache_dir,
                run_fn=lambda cmd, **kw: run_calls.append(cmd),
                which_fn=lambda n: f"/usr/bin/{n}",
                urlopen_fn=fake_urlopen,
            )
            self.assertEqual(out2, "tts(volc:cache)")
            self.assertEqual(len(captured_reqs), 2)  # zero extra HTTP requests!

            # Network failure falls back gracefully to macOS `say`.
            def fail_urlopen(req, timeout=None):
                raise OSError("network down")

            out3 = play_notification(
                state=STATE_ERROR,
                session_name="sensepad",
                window_name="新任务",
                provider="codex",
                config=cfg,
                cache_dir=cache_dir,
                run_fn=lambda cmd, **kw: run_calls.append(cmd),
                which_fn=lambda n: f"/usr/bin/{n}",
                urlopen_fn=fail_urlopen,
            )
            self.assertEqual(out3, "tts(say:Tingting)[fallback]")
            self.assertEqual(run_calls[-1][0], "/usr/bin/say")

    def test_silence_and_restore_tmux_bell_is_reversible(self) -> None:
        class FakeTmux:
            def __init__(self) -> None:
                self.opts = {"bell-action": "any"}

            def get_global_option(self, opt: str):
                return self.opts.get(opt)

            def set_global_option(self, opt: str, val: str) -> None:
                self.opts[opt] = val

            def run(self, *args, check=True):
                if len(args) >= 3 and args[0] == "set-option" and args[1] == "-gu":
                    self.opts.pop(args[2], None)
                return mock.MagicMock(returncode=0, stdout="")

        tmux = FakeTmux()
        self.assertTrue(silence_tmux_bell(tmux))
        self.assertEqual(tmux.opts["bell-action"], "none")
        self.assertEqual(tmux.opts[PREV_BELL_ACTION_OPTION], "any")
        self.assertFalse(silence_tmux_bell(tmux))

        self.assertTrue(restore_tmux_bell(tmux))
        self.assertEqual(tmux.opts["bell-action"], "any")
        self.assertNotIn(PREV_BELL_ACTION_OPTION, tmux.opts)

    def test_tone_spec_synthesis_and_cache(self) -> None:
        # Built-in presets
        for preset in ("rise", "double", "fall", "single", "soft", "crisp", "triple"):
            self.assertEqual(parse_tone_spec(preset), TONE_PRESETS[preset])

        # Custom freq:ms sequence with pause and clamping
        custom = parse_tone_spec("880:50,0:25,9999:800")
        self.assertEqual(custom, ((880.0, 50), (0.0, 25), (4000.0, 500)))

        # Invalid specs rejected cleanly
        self.assertIsNone(parse_tone_spec(""))
        self.assertIsNone(parse_tone_spec("unknown_preset"))
        self.assertIsNone(parse_tone_spec("880:0"))
        self.assertIsNone(parse_tone_spec("-100:50"))

        wav_bytes = synthesize_tone_wav(((880.0, 40), (0.0, 20), (1175.0, 50)))
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertIn(b"WAVE", wav_bytes[:16])
        self.assertGreater(len(wav_bytes), 1000)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "tones"
            p1 = ensure_tone_wav("rise", cache_dir=tdir)
            self.assertIsNotNone(p1)
            assert p1 is not None
            self.assertTrue(p1.is_file())
            self.assertEqual(stat.S_IMODE(p1.stat().st_mode), 0o600)
            mtime1 = p1.stat().st_mtime_ns
            p2 = ensure_tone_wav("rise", cache_dir=tdir)
            self.assertEqual(p1, p2)
            self.assertEqual(p2.stat().st_mtime_ns, mtime1)

    def test_layered_mode_resolution_and_tone_playback(self) -> None:
        cfg = NotifierConfig(
            enabled=True,
            mode="tone",
            foreground_mode="silent",
            state_modes={STATE_ERROR: "tts"},
            tones={STATE_DONE: "rise", STATE_WAITING: "double", STATE_ERROR: "fall"},
        )
        # Background window: done -> tone, error -> tts
        self.assertEqual(cfg.resolve_mode(STATE_DONE, window_active=False), "tone")
        self.assertEqual(cfg.resolve_mode(STATE_WAITING, window_active=False), "tone")
        self.assertEqual(cfg.resolve_mode(STATE_ERROR, window_active=False), "tts")
        # Foreground window: foreground_mode takes precedence
        self.assertEqual(cfg.resolve_mode(STATE_DONE, window_active=True), "silent")
        self.assertEqual(cfg.resolve_mode(STATE_ERROR, window_active=True), "silent")
        # tmux override takes precedence over foreground_mode and state_modes
        self.assertEqual(cfg.resolve_mode(STATE_DONE, window_active=True, override_mode="tone"), "tone")
        self.assertEqual(cfg.resolve_mode(STATE_ERROR, window_active=False, override_mode="off"), "silent")
        self.assertEqual(cfg.resolve_mode(STATE_ERROR, window_active=False, override_mode="inherit"), "tts")
        # Non-notified state stays silent even with override
        self.assertEqual(cfg.resolve_mode(STATE_WORKING, window_active=False, override_mode="tone"), "silent")

        # Master mute overrides everything
        muted = NotifierConfig(enabled=False, mode="tone", state_modes={STATE_ERROR: "tts"})
        self.assertFalse(muted.is_active)
        self.assertEqual(muted.resolve_mode(STATE_ERROR, override_mode="tts"), "silent")

        # Play tone and tone+tts
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "tones"
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)

            out_tone = play_notification(
                state=STATE_DONE,
                session_name="proj",
                window_name="任务",
                provider="codex",
                config=cfg,
                tone_cache_dir=tdir,
                run_fn=fake_run,
                which_fn=lambda n: f"/usr/bin/{n}",
            )
            self.assertEqual(out_tone, "tone(rise)")
            self.assertEqual(calls[-1][0], "/usr/bin/afplay")
            self.assertTrue(calls[-1][-1].endswith(".wav"))

            out_combo = play_notification(
                state=STATE_WAITING,
                session_name="proj",
                window_name="任务",
                provider="codex",
                config=cfg,
                mode_override="tone+tts",
                tone_cache_dir=tdir,
                run_fn=fake_run,
                which_fn=lambda n: f"/usr/bin/{n}",
            )
            self.assertEqual(out_combo, "tone(double)+tts(say:Tingting)")

    def test_service_respects_tmux_notify_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path, _ = init_notifier_config(root / "notifier.json", mode="tts")
            log = root / "status.log"
            tmux = mock.Mock(socket_path=str(root / "socket"))
            tmux.get_pane_context.return_value = PaneContext(
                tmux.socket_path, "server", "$0", "sess", "@1", "win",
                True, "%27", "/dev/tty0",
            )
            tmux.get_pane_option.return_value = None
            router = mock.Mock()
            router.route_record.return_value = DeliveryReport(True, True, "auto")
            service = StatusService(
                tmux, store=TmuxPaneStateStore(tmux, lock_dir=root), router=router,
                logger=SafeLogger(log), notifier_config_path=cfg_path,
                summarizer_config_path=root / "no-summary.json", route_mode="auto",
            )

            # @ai-status-notify = off suppresses worker spawn completely
            tmux.run.return_value = mock.MagicMock(stdout="off\n")
            with mock.patch.object(service, "refresh_displays"), mock.patch("subprocess.Popen") as popen:
                service.process_event("%27", StatusEvent("antigravity", "agy", STATE_DONE, "Stop"))
            popen.assert_not_called()

            # @ai-status-notify = tone spawns worker with override_mode="tone"
            tmux.run.return_value = mock.MagicMock(stdout="tone\n")
            with mock.patch.object(service, "refresh_displays"), mock.patch("subprocess.Popen") as popen:
                service.process_event("%27", StatusEvent("antigravity", "agy", STATE_ERROR, "Stop"))
            popen.assert_called_once()
            argv = popen.call_args.args[0]
            job_file = Path(argv[argv.index("--job-file") + 1])
            job_data = json.loads(job_file.read_text(encoding="utf-8"))
            self.assertEqual(job_data["override_mode"], "tone")
            self.assertTrue(job_data["window_active"])

    def test_cli_notifier_on_off_set_tones_and_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"TMUX": "", "TMUX_PANE": ""}, clear=False):
            cfg_path = Path(tmp) / "notifier.json"

            # `notifier on` initializes with tone mode when no config exists
            self.assertEqual(main(["notifier", "on", "--config", str(cfg_path)]), 0)
            cfg = load_notifier_config(cfg_path)
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.mode, "tone")

            # `notifier set` updates foreground_mode, state_modes, tones
            self.assertEqual(
                main([
                    "notifier", "set", "--config", str(cfg_path),
                    "--mode", "tts",
                    "--foreground-mode", "tone",
                    "--state-mode", "done=tone",
                    "--state-mode", "error=tts",
                    "--tone", "done=crisp",
                    "--volume", "0.4",
                ]),
                0,
            )
            cfg = load_notifier_config(cfg_path)
            self.assertEqual(cfg.mode, "tts")
            self.assertEqual(cfg.foreground_mode, "tone")
            self.assertEqual(cfg.state_modes, {"done": "tone", "error": "tts"})
            self.assertEqual(cfg.tones["done"], "crisp")
            self.assertAlmostEqual(cfg.volume, 0.4)

            # `notifier off` mutes while preserving mode & settings
            self.assertEqual(main(["notifier", "off", "--config", str(cfg_path)]), 0)
            cfg = load_notifier_config(cfg_path)
            self.assertFalse(cfg.enabled)
            self.assertEqual(cfg.mode, "tts")
            self.assertEqual(cfg.foreground_mode, "tone")

            # Tweaking volume while off keeps it off
            self.assertEqual(main(["notifier", "set", "--config", str(cfg_path), "--volume", "0.3"]), 0)
            self.assertFalse(load_notifier_config(cfg_path).enabled)

            # `notifier on` re-enables with previous mode preserved
            self.assertEqual(main(["notifier", "on", "--config", str(cfg_path)]), 0)
            cfg = load_notifier_config(cfg_path)
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.mode, "tts")

            # `notifier tones` & `notifier status` succeed
            self.assertEqual(main(["notifier", "tones", "--config", str(cfg_path)]), 0)
            self.assertEqual(main(["notifier", "status", "--config", str(cfg_path)]), 0)

            # `notifier test all --mode tone` previews all 3 states
            with mock.patch("tmux_ai_status.cli.play_notification", return_value="tone(ok)") as play, \
                    mock.patch("tmux_ai_status.cli.time.sleep"):
                self.assertEqual(
                    main(["notifier", "test", "all", "--mode", "tone", "--config", str(cfg_path)]),
                    0,
                )
            self.assertEqual([c.kwargs["state"] for c in play.call_args_list], ["done", "waiting", "error"])
            self.assertTrue(all(c.kwargs["mode_override"] == "tone" for c in play.call_args_list))

    def test_system_mute_detection_and_skip_tts_playback(self) -> None:
        self.assertTrue(parse_macos_volume_settings("output volume:44, input volume:45, alert volume:100, output muted:true"))
        self.assertTrue(parse_macos_volume_settings("output volume:0, input volume:45, alert volume:100, output muted:false"))
        self.assertFalse(parse_macos_volume_settings("output volume:44, input volume:45, alert volume:100, output muted:false"))
        self.assertFalse(parse_macos_volume_settings("output volume:missing value, input volume:45, alert volume:100, output muted:false"))
        self.assertFalse(parse_macos_volume_settings(""))

        with mock.patch("tmux_ai_status.core.notifier.sys.platform", "darwin"):
            self.assertTrue(
                is_system_muted(
                    run_fn=lambda *a, **kw: mock.MagicMock(returncode=0, stdout="output volume:50, output muted:true\n"),
                    which_fn=lambda n: "/usr/bin/osascript",
                )
            )
            self.assertFalse(
                is_system_muted(
                    run_fn=lambda *a, **kw: mock.MagicMock(returncode=0, stdout="output volume:50, output muted:false\n"),
                    which_fn=lambda n: "/usr/bin/osascript",
                )
            )

        # When muted and respect_system_mute=True (default): Volc TTS makes zero HTTP calls and zero playback calls.
        volc_cfg = VolcTTSConfig(api_key="k", voice_id="v")
        cfg = NotifierConfig(enabled=True, mode="tts", tts_provider="volc", volc_tts=volc_cfg)
        http_calls = []
        run_calls = []
        out = play_notification(
            state=STATE_DONE,
            session_name="proj",
            window_name="任务",
            provider="codex",
            config=cfg,
            is_muted_fn=lambda: True,
            run_fn=lambda cmd, **kw: run_calls.append(cmd),
            which_fn=lambda n: f"/usr/bin/{n}",
            urlopen_fn=lambda *a, **kw: http_calls.append(a),
        )
        self.assertEqual(out, "muted")
        self.assertEqual(http_calls, [])
        self.assertEqual(run_calls, [])

        # Respecting system mute=False still speaks even when muted.
        cfg_force = NotifierConfig(enabled=True, mode="tts", tts_provider="say", respect_system_mute=False)
        out2 = play_notification(
            state=STATE_DONE,
            session_name="proj",
            window_name="任务",
            provider="codex",
            config=cfg_force,
            is_muted_fn=lambda: True,
            run_fn=lambda cmd, **kw: run_calls.append(cmd),
            which_fn=lambda n: f"/usr/bin/{n}",
        )
        self.assertEqual(out2, "tts(say:Tingting)")
        self.assertEqual(len(run_calls), 1)

        # execute_notify_job returns "muted" without consuming cooldown.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "notifier.json"
            save_notifier_config(
                NotifierConfig(enabled=True, mode="tts", cooldown_seconds=30.0, config_path=cfg_path),
                cfg_path,
            )

            def make_job(name: str) -> Path:
                p = tmp_dir / name
                p.write_text(
                    json.dumps(
                        {
                            "pane_id": "%27",
                            "state": STATE_DONE,
                            "session_name": "proj",
                            "window_name": "测试任务",
                            "provider": "codex",
                            "config_path": str(cfg_path),
                            "work_dir": str(tmp_dir),
                        }
                    ),
                    encoding="utf-8",
                )
                return p

            out_muted = execute_notify_job(
                make_job("m1.json"),
                is_muted_fn=lambda: True,
                run_fn=lambda cmd, **kw: run_calls.append(cmd),
                which_fn=lambda n: f"/usr/bin/{n}",
            )
            self.assertEqual(out_muted, "muted")
            # Immediately unmuting still plays because muted event didn't trigger cooldown.
            out_unmuted = execute_notify_job(
                make_job("m2.json"),
                is_muted_fn=lambda: False,
                run_fn=lambda cmd, **kw: run_calls.append(cmd),
                which_fn=lambda n: f"/usr/bin/{n}",
            )
            self.assertEqual(out_unmuted, "tts(say:Tingting)")

            # CLI flag toggles respect_system_mute cleanly.
            with mock.patch.dict(os.environ, {"TMUX": "", "TMUX_PANE": ""}, clear=False):
                self.assertEqual(
                    main(["notifier", "set", "--config", str(cfg_path), "--respect-system-mute", "off"]),
                    0,
                )
                self.assertFalse(load_notifier_config(cfg_path).respect_system_mute)
                self.assertEqual(
                    main(["notifier", "set", "--config", str(cfg_path), "--respect-system-mute", "on"]),
                    0,
                )
                self.assertTrue(load_notifier_config(cfg_path).respect_system_mute)


if __name__ == "__main__":
    unittest.main()
