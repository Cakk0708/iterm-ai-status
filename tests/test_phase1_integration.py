import concurrent.futures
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
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if __package__:
    from ._notification_guard import isolate_notifications
else:
    from _notification_guard import isolate_notifications

from tmux_ai_status.core.router import StatusRouter
from tmux_ai_status.core.notifier import load_notifier_config
from tmux_ai_status.core.service import SafeLogger, StatusService
from tmux_ai_status.core.state_store import TmuxPaneStateStore
from tmux_ai_status.models import STATE_DONE, STATE_WORKING, StatusEvent
from tmux_ai_status.providers.antigravity import AntigravityProvider
from tmux_ai_status.terminals.iterm2 import TerminalTransportError
from tmux_ai_status.terminals.osc7501 import task_id_for_pane
from tmux_ai_status.tmux.client import TmuxClient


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

    def drain(self, duration: float = 0.3) -> bytes:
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


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for Phase 1 integration tests")
class Phase1IntegrationTests(unittest.TestCase):
    """End-to-end Phase 1 tests against a dedicated isolated tmux server socket."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        isolate_notifications(self, self.tmpdir.name)
        self.socket_path = str(Path(self.tmpdir.name) / "tmux.sock")
        self.lock_dir = Path(self.tmpdir.name) / "locks"
        self.log_path = Path(self.tmpdir.name) / "status.log"
        self.clients: list[_PtyClient] = []

        self._raw_tmux("new-session", "-d", "-s", "projA", "-n", "win0", "sleep 300")
        self._raw_tmux("new-window", "-d", "-t", "projA", "-n", "win1", "sleep 300")
        self._raw_tmux("new-session", "-d", "-s", "projB", "-n", "winB", "sleep 300")
        self._raw_tmux("new-session", "-d", "-s", "detached", "-n", "winD", "sleep 300")
        # Explicitly keep allow-passthrough OFF to prove Route B does not depend on it.
        self._raw_tmux("set-option", "-g", "allow-passthrough", "off")

        self.tmux = TmuxClient(self.socket_path)
        self.store = TmuxPaneStateStore(self.tmux, lock_dir=self.lock_dir)
        self.logger = SafeLogger(self.log_path)
        self.provider = AntigravityProvider(check_legacy_fn=lambda: False)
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

    def _service(self, *, tty_writer=None, route_mode="auto") -> StatusService:
        router = StatusRouter(
            self.tmux,
            route_mode=route_mode,
            tty_writer=tty_writer or (lambda t, p: __import__("tmux_ai_status.terminals.iterm2", fromlist=["write_tty"]).write_tty(t, p)),
            allow_unknown_termtype=True,  # synthetic PTY client has no XTVERSION response
        )
        return StatusService(
            self.tmux,
            store=self.store,
            router=router,
            logger=self.logger,
            summarizer_config_path=Path(self.tmpdir.name) / "no-summarizer.json",
        )

    def test_synthetic_events_are_silent_in_service_and_tmux_hooks(self) -> None:
        config = load_notifier_config()
        self.assertEqual(config.config_path.parent, Path(self.tmpdir.name))
        self.assertFalse(config.is_active)
        key = "TMUX_AI_STATUS_NOTIFIER_CONFIG"
        self.assertEqual(self._raw_tmux("show-environment", "-g", key).stdout.strip(),
                         f"{key}={config.config_path}")
        svc = self._service()
        pane = self.panes["projA:win0"]
        for state in ("waiting", "done", "error"):
            record, report = svc.process_event(pane.pane_id, StatusEvent("codex", "codex", state, "Test"))
            self.assertTrue(report.changed)
            self.assertEqual(record.state, state)
        self.assertNotIn("notify=", self.log_path.read_text(encoding="utf-8"))

    def test_t02_t03_t05_hidden_window_parallel_panes_and_session_isolation(self) -> None:
        client_a = self._attach("projA")
        client_b = self._attach("projB")
        svc = self._service()

        p0 = self.panes["projA:win0"]
        p1 = self.panes["projA:win1"]  # hidden window (window_active=False)
        self.assertTrue(p0.window_active)
        self.assertFalse(p1.window_active)

        # Both win0 and hidden win1 start working
        resp0, rep0 = svc.handle_hook_payload(
            "antigravity", {"hookEventName": "PreInvocation"}, p0.pane_id, provider=self.provider
        )
        resp1, rep1 = svc.handle_hook_payload(
            "antigravity", {"hookEventName": "PreInvocation"}, p1.pane_id, provider=self.provider
        )
        self.assertEqual(resp0, {})
        self.assertEqual(resp1, {})
        self.assertEqual(rep0.sent_count, 1)
        self.assertEqual(rep1.sent_count, 1)
        self.assertNotEqual(rep0.task_id, rep1.task_id)

        # Hidden win1 finishes with Stop(done) -> MUST reach Client A, NOT Client B!
        client_a.drain(0.2)
        client_b.drain(0.2)
        resp_stop, rep_stop = svc.handle_hook_payload(
            "antigravity",
            {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            p1.pane_id,
            provider=self.provider,
        )
        self.assertEqual(resp_stop, {"decision": "stop"})
        self.assertTrue(rep_stop.stored)
        self.assertTrue(rep_stop.changed)
        self.assertEqual(rep_stop.sent_count, 1)

        out_a = client_a.drain(0.35)
        out_b = client_b.drain(0.35)
        expected_id = task_id_for_pane(p1.server_instance, p1.pane_id).encode("ascii")
        self.assertIn(b"\x1b]7501;id=" + expected_id + b":state=done:app=agy", out_a)
        self.assertNotIn(expected_id, out_b)

        # Repeated PreInvocation on win0 is deduplicated and does not overwrite win1's stored done
        _, rep0_dup = svc.handle_hook_payload(
            "antigravity", {"hookEventName": "PreInvocation"}, p0.pane_id, provider=self.provider
        )
        self.assertFalse(rep0_dup.changed)
        self.assertEqual(rep0_dup.sent_count, 0)

        rec_p0 = self.store.get_pane(p0.pane_id)
        rec_p1 = self.store.get_pane(p1.pane_id)
        self.assertEqual(rec_p0.state, STATE_WORKING)
        self.assertEqual(rec_p1.state, STATE_DONE)
        self.assertTrue(rec_p1.unread)

        # Clear win1 removes stored state and sends scoped clear to Client A only
        clr_rep = svc.clear_pane(p1.pane_id)
        self.assertEqual(clr_rep.sent_count, 1)
        self.assertIsNone(self.store.get_pane(p1.pane_id))
        out_a_clr = client_a.drain(0.3)
        out_b_clr = client_b.drain(0.3)
        self.assertIn(b"\x1b]7501;id=" + expected_id + b":state=clear\x07", out_a_clr)
        self.assertNotIn(expected_id, out_b_clr)

    def test_t04_multi_pane_same_window_independent_records(self) -> None:
        self._attach("projA")
        p0 = self.panes["projA:win0"]
        split_pane = self._raw_tmux(
            "split-window", "-d", "-P", "-t", p0.pane_id, "-F", "#{pane_id}", "sleep 300"
        ).stdout.strip()
        svc = self._service()

        svc.process_event(p0.pane_id, StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation"))
        svc.process_event(split_pane, StatusEvent("antigravity", "agy", STATE_DONE, "Stop"))

        records = {r.pane_id: r for r in svc.list_status(session="projA")}
        self.assertEqual(records[p0.pane_id].state, STATE_WORKING)
        self.assertEqual(records[split_pane].state, STATE_DONE)

    def test_t07_detached_session_persists_state_with_zero_targets(self) -> None:
        svc = self._service()
        p_det = self.panes["detached:winD"]
        rec, rep = svc.process_event(
            p_det.pane_id,
            StatusEvent("antigravity", "agy", STATE_DONE, "Stop", reason="NO_TOOL_CALL", fully_idle=True),
        )
        self.assertTrue(rep.stored)
        self.assertEqual(rep.targets_found, 0)
        self.assertEqual(rep.sent_count, 0)
        self.assertEqual(rec.state, STATE_DONE)
        stored = self.store.get_pane(p_det.pane_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.state, STATE_DONE)

    def test_t15_transport_failure_preserves_tmux_state_and_diagnostics(self) -> None:
        self._attach("projA")
        p1 = self.panes["projA:win1"]

        def failing_writer(_tty, _pkt):
            raise TerminalTransportError("tty_write_timeout")

        svc = self._service(tty_writer=failing_writer)
        rec, rep = svc.process_event(
            p1.pane_id,
            StatusEvent("antigravity", "agy", STATE_DONE, "Stop", reason="NO_TOOL_CALL", fully_idle=True),
        )
        self.assertTrue(rep.stored)
        self.assertEqual(rep.sent_count, 0)
        self.assertEqual(len(rep.failed), 1)
        self.assertEqual(rep.failed[0].detail, "tty_write_timeout")
        # State MUST remain queryable in tmux even though terminal transport failed.
        self.assertEqual(self.store.get_pane(p1.pane_id).state, STATE_DONE)
        self.assertIn("stored=ok", self.log_path.read_text(encoding="utf-8"))
        self.assertIn("failed=1(tty_write_timeout)", self.log_path.read_text(encoding="utf-8"))

    def test_concurrent_pane_updates_under_per_server_lock(self) -> None:
        p0 = self.panes["projA:win0"]
        p1 = self.panes["projA:win1"]
        svc = self._service(tty_writer=lambda _t, p: len(p))

        def run_seq(pane_id: str) -> None:
            for i in range(4):
                svc.process_event(
                    pane_id,
                    StatusEvent("antigravity", "agy", STATE_WORKING, "PreInvocation", run_id=f"r-{pane_id}-{i}"),
                )
                svc.process_event(
                    pane_id,
                    StatusEvent("antigravity", "agy", STATE_DONE, "Stop", run_id=f"r-{pane_id}-{i}"),
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_seq, p0.pane_id)
            f2 = pool.submit(run_seq, p1.pane_id)
            f1.result()
            f2.result()

        r0 = self.store.get_pane(p0.pane_id)
        r1 = self.store.get_pane(p1.pane_id)
        self.assertEqual(r0.state, STATE_DONE)
        self.assertEqual(r1.state, STATE_DONE)
        self.assertEqual(r0.sequence, 8)
        self.assertEqual(r1.sequence, 8)


if __name__ == "__main__":
    unittest.main()
