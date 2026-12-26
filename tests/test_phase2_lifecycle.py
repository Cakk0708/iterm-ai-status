import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if __package__:
    from ._notification_guard import isolate_notifications
else:
    from _notification_guard import isolate_notifications

from tmux_ai_status.core.aggregator import (
    aggregate_sessions,
    aggregate_window,
    priority_state_for_records,
    render_window_badge,
    render_session_badge,
)
from tmux_ai_status.core.client_sync import ClientDeliveryCache, desired_osc_state
from tmux_ai_status.core.router import StatusRouter
from tmux_ai_status.core.service import SafeLogger, StatusService
from tmux_ai_status.core.state_store import TmuxPaneStateStore
from tmux_ai_status.models import (
    PaneRecord,
    SCHEMA_VERSION,
    STATE_BACKGROUND,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_UNKNOWN,
    STATE_WAITING,
    STATE_WORKING,
    StatusEvent,
)
from tmux_ai_status.providers.antigravity import AntigravityProvider
from tmux_ai_status.terminals.osc7501 import task_id_for_pane
from tmux_ai_status.tmux.client import TmuxClient
from tmux_ai_status.tmux.hooks import install_hooks, list_installed_hooks, uninstall_hooks
from tmux_ai_status.tmux.titles import configure_titles
from tmux_ai_status.tmux.status_line import (
    INDICATOR_FORMAT_SNIPPET,
    WINDOW_BADGE_OPTION,
    condense_task_label,
    disable_window_indicators,
    enable_window_indicators,
    is_indicators_enabled,
)


def _rec(pane_id: str, state: str, *, unread: bool = False, window_id: str = "@1", session_id: str = "$1") -> PaneRecord:
    return PaneRecord(
        schema_version=SCHEMA_VERSION,
        server_instance="100-200",
        session_id=session_id,
        window_id=window_id,
        pane_id=pane_id,
        provider="antigravity",
        app="agy",
        run_id="run-1",
        state=state,
        sequence=1,
        updated_at="2026-12-25T16:00:00+08:00",
        unread=unread,
        session_name="ai",
        window_name="agy",
    )


class AggregatorAndBadgeUnitTests(unittest.TestCase):
    def test_session_title_modes_and_ack(self):
        records = [_rec(f"%{idx}", state, unread=True) for idx, state in enumerate((
            STATE_DONE, STATE_WAITING, STATE_WORKING, STATE_ERROR, STATE_BACKGROUND,
            STATE_UNKNOWN, STATE_WORKING,
        ))]
        records.append(_rec("%7", STATE_ERROR, unread=False))
        summary = aggregate_sessions(records)[0]
        self.assertEqual(render_session_badge(summary), "[?1 ✗1 ✓1 …2 ↻1 ~1]")
        self.assertEqual(render_session_badge(summary, ascii_only=True, show_background=False), "[?1 !1 v1 *3 ~1]")
        self.assertEqual(render_session_badge(summary, mode="detailed"), "[等待1 失败1 完成1 运行2 后台1 未知1]")
        self.assertEqual(render_session_badge(summary, mode="progress"), "[1/7 ?1 ✗1 …2 ↻1 ~1]")
        self.assertEqual(render_session_badge(summary, mode="native"), "")
        self.assertEqual(render_session_badge(aggregate_sessions(records[-1:])[0]), "")

    def test_priority_ordering_and_badges(self) -> None:
        r_idle = _rec("%1", STATE_IDLE)
        r_work = _rec("%2", STATE_WORKING)
        r_bg = _rec("%3", STATE_BACKGROUND)
        r_done_read = _rec("%4", STATE_DONE, unread=False)
        r_done_unread = _rec("%5", STATE_DONE, unread=True)
        r_err = _rec("%6", STATE_ERROR, unread=True)
        r_wait = _rec("%7", STATE_WAITING, unread=True)

        self.assertEqual(priority_state_for_records([r_idle, r_done_read]), STATE_DONE)
        self.assertEqual(priority_state_for_records([r_done_read, r_work]), STATE_WORKING)
        self.assertEqual(priority_state_for_records([r_work, r_done_unread]), STATE_DONE)
        self.assertEqual(priority_state_for_records([r_done_unread, r_err]), STATE_ERROR)
        self.assertEqual(priority_state_for_records([r_err, r_wait]), STATE_WAITING)

        win = aggregate_window("$1", "@1", "agy", [r_work, r_bg, r_done_unread])
        self.assertEqual(win.working, 1)
        self.assertEqual(win.background, 1)
        self.assertEqual(win.unread_done, 1)
        self.assertEqual(render_window_badge(win), "[✓…↻]")
        self.assertEqual(render_window_badge(win, ascii_only=True), "[v*+]")

        # Idle + read-done produce empty badge so status bar stays quiet
        quiet = aggregate_window("$1", "@1", "agy", [r_idle, r_done_read])
        self.assertEqual(render_window_badge(quiet), "")

    def test_desired_osc_state_for_ack_and_unknown(self) -> None:
        self.assertEqual(desired_osc_state(_rec("%1", STATE_DONE, unread=True)), "done")
        self.assertEqual(desired_osc_state(_rec("%1", STATE_DONE, unread=False)), "idle")
        self.assertEqual(desired_osc_state(_rec("%1", STATE_ERROR, unread=False)), "idle")
        self.assertIsNone(desired_osc_state(_rec("%1", STATE_UNKNOWN)))

    def test_condense_task_label_chinese_english_paths_and_sanitization(self) -> None:
        self.assertEqual(
            condense_task_label("请你帮我排查 handleGenertor 报错\n附带大段日志"),
            "排查 handleGenert…",
        )
        self.assertEqual(
            condense_task_label("修改 /tmp/project/src/app.py 逻辑"),
            "修改 app.py 逻辑",
        )
        self.assertEqual(
            condense_task_label("Please fix #{session_id} `bell` highlight!"),
            "fix session_id be…",
        )
        self.assertEqual(
            condense_task_label("组织与店铺多对一改造分析"),
            "组织与店铺多对一…",
        )
        self.assertIsNone(condense_task_label("   \n\t  "))

    def test_session_aggregation(self) -> None:
        summaries = aggregate_sessions([
            _rec("%1", STATE_WORKING, window_id="@1", session_id="$1"),
            _rec("%2", STATE_DONE, unread=True, window_id="@2", session_id="$1"),
            _rec("%3", STATE_ERROR, unread=True, window_id="@3", session_id="$2"),
        ])
        self.assertEqual(len(summaries), 2)
        s1, s2 = summaries
        self.assertEqual(s1.session_id, "$1")
        self.assertEqual(s1.priority_state, STATE_DONE)
        self.assertEqual(s1.working, 1)
        self.assertEqual(s1.unread_done, 1)
        self.assertEqual(len(s1.windows), 2)
        self.assertEqual(s2.priority_state, STATE_ERROR)


class _PtyClient:
    def __init__(self, socket_path: str, session_name: str):
        self.master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        self.slave_tty = os.ttyname(slave_fd)

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        self.proc = subprocess.Popen(
            ["tmux", "-S", socket_path, "attach-session", "-t", session_name],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=os.setsid,
            env=env,
        )
        os.close(slave_fd)

    def drain(self, duration: float = 0.35) -> bytes:
        buf = bytearray()
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            ready, _, _ = select.select([self.master_fd], [], [], min(0.05, remaining))
            if ready:
                try:
                    chunk = os.read(self.master_fd, 65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                except OSError:
                    break
        return bytes(buf)

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass
        try:
            os.close(self.master_fd)
        except OSError:
            pass


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for Phase 2 integration tests")
class Phase2LifecycleIntegrationTests(unittest.TestCase):
    """Isolated tmux server tests for sync, session switching, ack, GC, badges, and hooks."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        isolate_notifications(self, self.tmpdir.name)
        self.socket_path = str(Path(self.tmpdir.name) / "tmux.sock")
        self.state_dir = Path(self.tmpdir.name) / "state"
        self.log_path = Path(self.tmpdir.name) / "status.log"
        self.clients: list[_PtyClient] = []

        self._raw_tmux("new-session", "-d", "-s", "sessA", "-n", "wA0", "sleep 300")
        self._raw_tmux("new-window", "-d", "-t", "sessA", "-n", "wA1", "sleep 300")
        self._raw_tmux("new-session", "-d", "-s", "sessB", "-n", "wB0", "sleep 300")
        self._raw_tmux("set-option", "-g", "allow-passthrough", "off")

        self.tmux = TmuxClient(self.socket_path)
        self.store = TmuxPaneStateStore(self.tmux, lock_dir=self.state_dir)
        self.cache = ClientDeliveryCache(self.socket_path, cache_dir=self.state_dir)
        self.logger = SafeLogger(self.log_path)
        self.panes = {f"{p.session_name}:{p.window_name}": p for p in self.tmux.list_all_panes()}

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        subprocess.run(["tmux", "-S", self.socket_path, "kill-server"], capture_output=True)
        self.tmpdir.cleanup()

    def _raw_tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["tmux", "-S", self.socket_path, "-f", "/dev/null", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )

    def _attach(self, session_name: str) -> _PtyClient:
        client = _PtyClient(self.socket_path, session_name)
        self.clients.append(client)
        time.sleep(0.4)
        client.drain(0.25)
        return client

    def _service(self) -> StatusService:
        router = StatusRouter(
            self.tmux,
            route_mode="auto",
            allow_unknown_termtype=True,
            client_cache=self.cache,
        )
        return StatusService(
            self.tmux,
            store=self.store,
            router=router,
            client_cache=self.cache,
            logger=self.logger,
            allow_unknown_termtype=True,
            summarizer_config_path=Path(self.tmpdir.name) / "no-summarizer.json",
        )

    def test_title_mixed_providers_linked_session_and_live_pty(self):
        svc = self._service()
        self.tmux.set_global_option("set-titles-string", "#S / #W")
        configure_titles(self.tmux, True)
        configure_titles(self.tmux, True)
        configure_titles(self.tmux, True, panes=True)
        a0 = self.panes["sessA:wA0"]
        a1 = self.panes["sessA:wA1"]
        b0 = self.panes["sessB:wB0"]
        self._raw_tmux("link-window", "-d", "-s", a1.window_id, "-t", "sessB:2")
        client = self._attach("sessA")
        def title(session):
            return self._raw_tmux("display-message", "-p", "-t", session + ":", "#{E:set-titles-string}").stdout.strip()
        svc.handle_hook_payload("codex", {"hook_event_name": "UserPromptSubmit"}, a0.pane_id)
        svc.handle_hook_payload("claude", {"hook_event_name": "PermissionRequest"}, a1.pane_id)
        svc.handle_hook_payload("antigravity", {"hookEventName": "Stop", "fullyIdle": False}, b0.pane_id,
                                provider=AntigravityProvider(check_legacy_fn=lambda: False))
        self.assertEqual(title("sessA"), "sessA [?1 …1] / wA0")
        self.assertEqual(title("sessB"), "sessB [?1 ↻1] / wB0")
        self.assertEqual(self.tmux.get_window_option(a1.window_id, WINDOW_BADGE_OPTION), "[?]")
        self.assertEqual(self.tmux.get_pane_option(a1.pane_id, "@ai_pane_status"), "claude [?]")
        self.assertIn(b"\x1b]0;" + title("sessA").encode(), client.drain())
        svc.handle_hook_payload("claude", {"hook_event_name": "Stop"}, a1.pane_id)
        self.assertEqual(title("sessA"), "sessA [✓1 …1] / wA0")
        self.assertEqual(title("sessB"), "sessB [✓1 ↻1] / wB0")
        self.assertEqual(svc.summarize(session="sessB")[0].to_dict()["counts"]["background"], 1)
        self._raw_tmux("unlink-window", "-t", "sessB:2")
        svc.handle_tmux_hook_event("window-unlinked")
        self.assertEqual(title("sessB"), "sessB [↻] / wB0")
        svc.ack_pane(a1.pane_id)
        self.assertEqual(title("sessA"), "sessA […] / wA0")
        svc.clear_pane(a0.pane_id)
        self.assertEqual(title("sessA"), "sessA / wA0")
        self._raw_tmux("kill-window", "-t", a1.window_id)
        svc.gc_dead_panes()
        self.assertEqual(title("sessA"), "sessA / wA0")
        configure_titles(self.tmux, False, panes=True)
        configure_titles(self.tmux, False)
        configure_titles(self.tmux, False)
        self.assertEqual(self.tmux.get_global_option("set-titles-string"), "#S / #W")
        self.assertEqual(self.tmux.get_global_option("set-titles"), "off")
        self.assertEqual(self.tmux.get_global_window_option("pane-border-status"), "off")
        self.assertIsNone(self.tmux.get_pane_option(b0.pane_id, "@ai_pane_status"))

    def test_mixed_panes_options_and_last_pane_removal(self):
        svc = self._service()
        configure_titles(self.tmux, True)
        a0 = self.panes["sessA:wA0"]
        a1 = self._raw_tmux("split-window", "-d", "-t", a0.pane_id, "-P", "-F", "#{pane_id}", "sleep 60").stdout.strip()
        def badge():
            return self._raw_tmux("display-message", "-p", "-t", a0.pane_id, "#{@ai_session_status}").stdout.strip()
        svc.process_event(a0.pane_id, StatusEvent("antigravity", "agy", STATE_BACKGROUND, "Stop"))
        svc.process_event(a1, StatusEvent("claude", "claude", STATE_ERROR, "StopFailure"))
        self.assertEqual(badge(), "[✗1 ↻1]")
        self.tmux.set_global_option("@ai-status-show-background", "off")
        self.tmux.set_global_option("@ai-status-show-provider", "on")
        self.tmux.set_global_option("@ai-status-ascii", "on")
        svc.refresh_displays()
        self.assertEqual(badge(), "[!1 *1]")
        self.assertEqual(self.tmux.get_window_option(a0.window_id, WINDOW_BADGE_OPTION), "[agy+claude !*]")
        svc.ack_pane(a1)
        self.assertEqual(badge(), "[*]")
        self.tmux.set_global_option("@ai-status-hide-acknowledged", "off")
        svc.refresh_displays()
        self.assertEqual(badge(), "[!1 *1]")
        self.assertFalse(self.store.get_pane(a1).unread)
        svc.clear_pane(a0.pane_id)
        self._raw_tmux("kill-pane", "-t", a1)
        svc.gc_dead_panes()
        self.assertEqual(badge(), "")

    def test_hook_without_utf8_locale_preserves_title(self):
        self.tmux.set_global_option("set-titles-string", "#S / 中文 #W")
        with patch.dict(os.environ, {"LC_ALL": "C"}, clear=True):
            configure_titles(self.tmux, True)
            configure_titles(self.tmux, False)
        self.assertEqual(self.tmux.get_global_option("set-titles-string"), "#S / 中文 #W")

    def test_custom_titles_and_user_edits(self):
        custom = "  #W - #S "
        self.tmux.set_global_option("set-titles", "on")
        self.tmux.set_global_option("set-titles-string", custom)
        self.tmux.set_global_window_option("pane-border-status", "bottom")
        configure_titles(self.tmux, True)
        configure_titles(self.tmux, True, panes=True)
        self._raw_tmux("set", "-ag", "set-titles-string", " edited")
        configure_titles(self.tmux, False)
        configure_titles(self.tmux, False, panes=True)
        self.assertEqual(self._raw_tmux("show", "-gv", "set-titles-string").stdout, custom + " edited\n")
        self.assertEqual(self.tmux.get_global_option("set-titles"), "on")
        self.assertEqual(self.tmux.get_global_window_option("pane-border-status"), "bottom")

    def test_t06_t19_session_switch_delta_sync_and_no_churn(self) -> None:
        svc = self._service()
        p_a0 = self.panes["sessA:wA0"]
        p_a1 = self.panes["sessA:wA1"]
        p_b0 = self.panes["sessB:wB0"]

        # Record states while detached (T07)
        svc.process_event(p_a0.pane_id, StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation"))
        svc.process_event(p_a1.pane_id, StatusEvent("antigravity", "agy", STATE_DONE, "Stop", reason="NO_TOOL_CALL"))
        svc.process_event(p_b0.pane_id, StatusEvent("antigravity", "agy", STATE_ERROR, "Stop", reason="ERROR"))

        # Client attaches to sessA -> force sync replays sessA tasks only
        client = self._attach("sessA")
        rep_attach = svc.sync(client_tty=client.slave_tty, force=True)
        self.assertEqual(len(rep_attach.emitted), 2)
        self.assertEqual(len(rep_attach.cleared), 0)
        out1 = client.drain(0.35)
        tid_a0 = task_id_for_pane(p_a0.server_instance, p_a0.pane_id).encode()
        tid_a1 = task_id_for_pane(p_a1.server_instance, p_a1.pane_id).encode()
        tid_b0 = task_id_for_pane(p_b0.server_instance, p_b0.pane_id).encode()
        self.assertIn(b"\x1b]7501;id=" + tid_a0 + b":state=working", out1)
        self.assertIn(b"\x1b]7501;id=" + tid_a1 + b":state=done", out1)
        self.assertNotIn(tid_b0, out1)

        # T19: repeat sync without changes emits 0 packets
        rep_noop = svc.sync(client_tty=client.slave_tty, force=False)
        self.assertEqual(len(rep_noop.emitted), 0)
        self.assertEqual(len(rep_noop.cleared), 0)

        # T06: switch client from sessA -> sessB
        self._raw_tmux("switch-client", "-c", client.slave_tty, "-t", "sessB")
        time.sleep(0.2)
        client.drain(0.2)
        rep_to_b = svc.sync(client_tty=client.slave_tty, force=False)
        self.assertEqual(len(rep_to_b.cleared), 2)
        self.assertEqual(len(rep_to_b.emitted), 1)
        out_b = client.drain(0.35)
        self.assertIn(b"\x1b]7501;id=" + tid_a0 + b":state=clear\x07", out_b)
        self.assertIn(b"\x1b]7501;id=" + tid_a1 + b":state=clear\x07", out_b)
        self.assertIn(b"\x1b]7501;id=" + tid_b0 + b":state=error", out_b)

        # Switch back sessB -> sessA restores A and clears B
        self._raw_tmux("switch-client", "-c", client.slave_tty, "-t", "sessA")
        time.sleep(0.2)
        client.drain(0.2)
        rep_back_a = svc.sync(client_tty=client.slave_tty, force=False)
        self.assertEqual(len(rep_back_a.cleared), 1)
        self.assertEqual(len(rep_back_a.emitted), 2)
        out_back = client.drain(0.35)
        self.assertIn(b"\x1b]7501;id=" + tid_b0 + b":state=clear\x07", out_back)
        self.assertIn(b"\x1b]7501;id=" + tid_a1 + b":state=done", out_back)

    def test_ack_preserves_diagnostic_and_clears_unread_badge(self) -> None:
        client = self._attach("sessA")
        svc = self._service()
        p_a1 = self.panes["sessA:wA1"]

        svc.process_event(
            p_a1.pane_id,
            StatusEvent("antigravity", "agy", STATE_DONE, "Stop", reason="NO_TOOL_CALL", fully_idle=True),
        )
        self.assertEqual(self.tmux.get_window_option(p_a1.window_id, WINDOW_BADGE_OPTION), "[✓]")
        client.drain(0.25)

        rec, rep = svc.ack_pane(p_a1.pane_id)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.state, STATE_DONE)
        self.assertEqual(rec.reason, "NO_TOOL_CALL")
        self.assertFalse(rec.unread)
        self.assertEqual(rep.sent_count, 1)
        self.assertIsNone(self.tmux.get_window_option(p_a1.window_id, WINDOW_BADGE_OPTION))

        out = client.drain(0.3)
        tid_a1 = task_id_for_pane(p_a1.server_instance, p_a1.pane_id).encode()
        self.assertIn(b"\x1b]7501;id=" + tid_a1 + b":state=idle", out)

        # Second ack is a clean no-op
        _, rep2 = svc.ack_pane(p_a1.pane_id)
        self.assertFalse(rep2.changed)
        self.assertEqual(rep2.sent_count, 0)

    def test_t12_pane_died_marks_unknown_and_kill_pane_gc_clears_client(self) -> None:
        client = self._attach("sessA")
        svc = self._service()

        # 1. Pane with remain-on-exit dies while working -> marked UNKNOWN, never DONE
        p_die = self._raw_tmux(
            "new-window", "-d", "-P", "-t", "sessA", "-n", "dieWin", "-F", "#{pane_id}", "sleep 30"
        ).stdout.strip()
        self._raw_tmux("set-option", "-p", "-t", p_die, "remain-on-exit", "on")
        p_die_ctx = self.tmux.get_pane_context(p_die)
        svc.process_event(p_die, StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation"))
        client.drain(0.25)

        rep_died = svc.handle_pane_died(p_die)
        self.assertIsNotNone(rep_died)
        self.assertEqual(rep_died.sent_count, 1)
        rec_died = self.store.get_pane(p_die)
        self.assertEqual(rec_died.state, STATE_UNKNOWN)
        self.assertEqual(rec_died.reason, "PANE_DIED")
        tid_die = task_id_for_pane(p_die_ctx.server_instance, p_die).encode()
        self.assertIn(b"\x1b]7501;id=" + tid_die + b":state=clear\x07", client.drain(0.3))

        # 2. Pane killed while working -> GC clears its cached ID while keeping live pane
        p_live = self.panes["sessA:wA0"]
        p_kill = self._raw_tmux(
            "new-window", "-d", "-P", "-t", "sessA", "-n", "killWin", "-F", "#{pane_id}", "sleep 300"
        ).stdout.strip()
        p_kill_ctx = self.tmux.get_pane_context(p_kill)
        svc.process_event(p_live.pane_id, StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation"))
        svc.process_event(p_kill, StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation"))
        client.drain(0.25)

        self._raw_tmux("kill-pane", "-t", p_kill)
        gc_rep = svc.gc_dead_panes()
        self.assertEqual(len(gc_rep.cleared), 1)
        tid_kill = task_id_for_pane(p_kill_ctx.server_instance, p_kill).encode()
        tid_live = task_id_for_pane(p_live.server_instance, p_live.pane_id).encode()
        out_gc = client.drain(0.3)
        self.assertIn(b"\x1b]7501;id=" + tid_kill + b":state=clear\x07", out_gc)
        self.assertNotIn(b"\x1b]7501;id=" + tid_live + b":state=clear\x07", out_gc)

    def test_t18_non_destructive_indicators_and_managed_hooks_e2e(self) -> None:
        # Simulate user's tmux-continuum status-right and existing [0] hook
        continuum_right = "#(/Users/example/.tmux/plugins/tmux-continuum/scripts/continuum_save.sh) | %H:%M"
        self._raw_tmux("set-option", "-g", "status-right", continuum_right)
        orig_fmt = self.tmux.get_global_option("window-status-format")
        self._raw_tmux("set-hook", "-g", "client-attached[0]", "display-message 'user-hook'")

        self.assertFalse(is_indicators_enabled(self.tmux))
        self.assertTrue(enable_window_indicators(self.tmux))
        self.assertTrue(is_indicators_enabled(self.tmux))
        # Idempotent second enable
        self.assertFalse(enable_window_indicators(self.tmux))
        self.assertIn(INDICATOR_FORMAT_SNIPPET, self.tmux.get_global_option("window-status-format"))
        self.assertEqual(self.tmux.get_global_option("status-right"), continuum_right)

        # Verify exact rendered status layout: `<index>:<name>[✓]*` (compact, no extra spaces)
        p_a0 = self.panes["sessA:wA0"]
        self.tmux.rename_window(p_a0.window_id, "提交本次改造")
        self.tmux.set_window_option(p_a0.window_id, WINDOW_BADGE_OPTION, "[✓]")
        rendered = self.tmux.run(
            "display-message", "-p", "-t", p_a0.pane_id,
            self.tmux.get_global_option("window-status-current-format"),
        ).stdout.rstrip("\r\n")
        self.assertEqual(rendered, "0:提交本次改造[✓]*")

        # Install managed [98] hooks and verify live client-session-changed hook triggers sync
        install_hooks(self.tmux, extra_args=["--allow-unknown-termtype"])
        self.assertEqual(len(list_installed_hooks(self.tmux)), 8)
        self.assertTrue(any("client-attached[0]" in h for h in self.tmux.list_global_hooks()))

        # Populate a done state in sessB using default cache dir (matching _tmux-event),
        # attach to sessA, switch to sessB, and verify the [98] hook emits sessB's task automatically!
        default_svc = StatusService(self.tmux, logger=self.logger, allow_unknown_termtype=True)
        p_b0 = self.panes["sessB:wB0"]
        default_svc.process_event(p_b0.pane_id, StatusEvent("antigravity", "agy", STATE_DONE, "Stop"))
        client = self._attach("sessA")
        client.drain(0.25)
        self._raw_tmux("switch-client", "-c", client.slave_tty, "-t", "sessB")
        out_hook = client.drain(1.0)
        tid_b0 = task_id_for_pane(p_b0.server_instance, p_b0.pane_id).encode()
        self.assertIn(b"\x1b]7501;id=" + tid_b0 + b":state=done", out_hook)

        # Disable indicators & uninstall managed hooks -> exact restoration
        self.assertEqual(self.tmux.get_global_window_option("window-status-bell-style"), "default")
        self.assertTrue(disable_window_indicators(self.tmux))
        self.assertFalse(is_indicators_enabled(self.tmux))
        self.assertEqual(self.tmux.get_global_option("window-status-format"), orig_fmt)
        self.assertEqual(self.tmux.get_global_option("status-right"), continuum_right)
        self.assertEqual(self.tmux.get_global_window_option("window-status-bell-style"), "reverse")

        uninstall_hooks(self.tmux)
        self.assertEqual(list_installed_hooks(self.tmux), [])
        self.assertTrue(any("client-attached[0]" in h for h in self.tmux.list_global_hooks()))

    def test_auto_rename_generic_window_and_preserve_manual_names(self) -> None:
        # Match user's ~/.tmux.conf settings where automatic-rename & allow-rename are off
        self._raw_tmux("set-option", "-gw", "automatic-rename", "off")
        self._raw_tmux("set-option", "-gw", "allow-rename", "off")

        p_zsh = self._raw_tmux(
            "new-window", "-d", "-P", "-t", "sessA", "-n", "zsh", "-F", "#{pane_id}", "sleep 60"
        ).stdout.strip()
        p_manual = self._raw_tmux(
            "new-window", "-d", "-P", "-t", "sessA", "-n", "backend-api", "-F", "#{pane_id}", "sleep 60"
        ).stdout.strip()

        svc = self._service()
        titles = {"c1": None}
        provider = AntigravityProvider(
            check_legacy_fn=lambda: False,
            fetch_title_fn=lambda cid: titles.get(cid),
        )

        # Turn 1 PreInvocation before AI title exists -> condenses lastUserInput
        svc.handle_hook_payload(
            "antigravity",
            {
                "hookEventName": "PreInvocation",
                "conversationId": "c1",
                "lastUserInput": "帮我重构多任务状态管理，不要覆盖其他窗口",
            },
            p_zsh,
            provider=provider,
        )
        ctx1 = self.tmux.get_pane_context(p_zsh)
        self.assertEqual(ctx1.window_name, "重构多任务状态管理")

        # Turn 2 / Stop once AGY generates concise AI title -> upgrades plugin-managed name
        titles["c1"] = "多任务状态管理重构"
        svc.handle_hook_payload(
            "antigravity",
            {
                "hookEventName": "Stop",
                "conversationId": "c1",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            },
            p_zsh,
            provider=provider,
        )
        ctx2 = self.tmux.get_pane_context(p_zsh)
        self.assertEqual(ctx2.window_name, "多任务状态管理重构")

        # Manually named window MUST NOT be overwritten
        svc.handle_hook_payload(
            "antigravity",
            {
                "hookEventName": "PreInvocation",
                "conversationId": "c2",
                "lastUserInput": "帮我排查接口报错",
            },
            p_manual,
            provider=provider,
        )
        ctx_manual = self.tmux.get_pane_context(p_manual)
        self.assertEqual(ctx_manual.window_name, "backend-api")

        # Privacy check: raw prompt text must NOT appear in diagnostic log
        log_text = self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""
        self.assertNotIn("不要覆盖其他窗口", log_text)
        self.assertNotIn("排查接口报错", log_text)


if __name__ == "__main__":
    unittest.main()
