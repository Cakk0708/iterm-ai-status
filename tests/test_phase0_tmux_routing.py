import json
import os
import pty
import select
import shutil
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path


def _raw_osc(payload: str) -> bytes:
    return b"\x1b]7501;" + payload.encode("ascii") + b"\x07"


def _dcs_osc(payload: str) -> bytes:
    return b"\x1bPtmux;\x1b\x1b]7501;" + payload.encode("ascii") + b"\x07\x1b\\"


def _write_tty(tty_path: str, data: bytes) -> None:
    fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        written = os.write(fd, data)
        if written != len(data):
            raise OSError(f"short write: {written} != {len(data)}")
    finally:
        os.close(fd)


class _PtyClient:
    """Attach a real tmux client over a PTY to observe raw bytes sent to the outer terminal."""

    def __init__(self, socket_name: str, target_session: str, control_mode: bool = False):
        self.master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        self.slave_tty = os.ttyname(slave_fd)

        cmd = ["tmux", "-L", socket_name]
        if control_mode:
            cmd.append("-CC")
        cmd.extend(["attach-session", "-t", target_session])

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)

        self.proc = subprocess.Popen(
            cmd,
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


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for isolated Phase 0 integration tests")
class Phase0TmuxRoutingTests(unittest.TestCase):
    """Isolated tmux server verification for Phase 0 routing, storage, and hook assumptions.

    Always runs against a dedicated temporary socket (-L) so the developer's default
    tmux server is never modified or killed.
    """

    def setUp(self) -> None:
        self.socket_name = f"tmux_ai_status_p0_{os.getpid()}_{int(time.monotonic() * 1000)}"
        self.clients: list[_PtyClient] = []
        self._tmux("new-session", "-d", "-s", "sessA", "-n", "win0", "sleep 300")
        self._tmux("new-window", "-d", "-t", "sessA", "-n", "win1", "sleep 300")
        self._tmux("new-session", "-d", "-s", "sessB", "-n", "winB", "sleep 300")
        self._tmux("new-session", "-d", "-s", "sessDetached", "-n", "winD", "sleep 300")

        self.panes = {}
        out = self._tmux(
            "list-panes", "-a", "-F",
            "#{session_id}\t#{session_name}\t#{window_id}\t#{window_name}\t#{window_active}\t#{pane_id}\t#{pane_tty}\t#{pid}\t#{start_time}",
        ).stdout.strip().splitlines()
        for line in out:
            sid, sname, wid, wname, wact, pid_pane, ptty, srv_pid, srv_start = line.split("\t")
            self.panes[f"{sname}:{wname}"] = {
                "session_id": sid,
                "window_id": wid,
                "window_active": wact,
                "pane_id": pid_pane,
                "pane_tty": ptty,
                "server_instance": f"{srv_pid}-{srv_start}",
            }

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        subprocess.run(["tmux", "-L", self.socket_name, "kill-server"], capture_output=True)

    def _tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["tmux", "-L", self.socket_name, "-f", "/dev/null", *args],
            capture_output=True,
            text=True,
            check=check,
            timeout=5,
        )

    def _attach(self, session_name: str, control_mode: bool = False) -> _PtyClient:
        client = _PtyClient(self.socket_name, session_name, control_mode=control_mode)
        self.clients.append(client)
        time.sleep(0.4)
        client.drain(0.25)
        return client

    def _resolve_client_ttys_for_window(self, window_id: str) -> list[str]:
        rows = self._tmux("list-windows", "-a", "-F", "#{window_id}\t#{session_id}").stdout.strip().splitlines()
        session_ids = {r.split("\t")[1] for r in rows if r.split("\t")[0] == window_id}
        ttys = set()
        for sid in session_ids:
            crows = self._tmux(
                "list-clients", "-t", sid, "-F", "#{client_tty}\t#{client_control_mode}"
            ).stdout.strip().splitlines()
            for crow in crows:
                ctty, cmode = crow.split("\t")
                if cmode == "0":
                    ttys.add(ctty)
        return sorted(ttys)

    def test_pane_user_option_isolation_and_unset(self) -> None:
        p_a0 = self.panes["sessA:win0"]["pane_id"]
        p_a1 = self.panes["sessA:win1"]["pane_id"]
        p_b0 = self.panes["sessB:winB"]["pane_id"]
        record = json.dumps({"schema_version": 1, "pane_id": p_a1, "state": "working"}, separators=(",", ":"))

        self._tmux("set-option", "-p", "-t", p_a1, "@ai_status_record", record)
        self.assertEqual(self._tmux("show-options", "-pv", "-t", p_a1, "@ai_status_record").stdout.strip(), record)
        self.assertEqual(self._tmux("show-options", "-pv", "-t", p_a0, "@ai_status_record", check=False).stdout.strip(), "")
        self.assertEqual(self._tmux("show-options", "-pv", "-t", p_b0, "@ai_status_record", check=False).stdout.strip(), "")

        self._tmux("set-option", "-pu", "-t", p_a1, "@ai_status_record")
        self.assertEqual(self._tmux("show-options", "-pv", "-t", p_a1, "@ai_status_record", check=False).stdout.strip(), "")

    def test_route_a_passthrough_on_blocks_hidden_window_while_all_delivers_isolated(self) -> None:
        client_a = self._attach("sessA")
        client_b = self._attach("sessB")

        # allow-passthrough on: visible pane delivers, hidden pane is dropped
        self._tmux("set-option", "-g", "allow-passthrough", "on")
        tok_vis = "id=tmux-ai-status/p0/vis:state=working:app=agy"
        _write_tty(self.panes["sessA:win0"]["pane_tty"], _dcs_osc(tok_vis))
        self.assertIn(_raw_osc(tok_vis), client_a.drain(0.3))
        self.assertNotIn(_raw_osc(tok_vis), client_b.drain(0.3))

        tok_hid_on = "id=tmux-ai-status/p0/hid-on:state=done:app=agy"
        _write_tty(self.panes["sessA:win1"]["pane_tty"], _dcs_osc(tok_hid_on))
        self.assertNotIn(_raw_osc(tok_hid_on), client_a.drain(0.3))
        self.assertNotIn(_raw_osc(tok_hid_on), client_b.drain(0.3))

        # allow-passthrough all: hidden pane delivers to Session A only
        self._tmux("set-option", "-g", "allow-passthrough", "all")
        tok_hid_all = "id=tmux-ai-status/p0/hid-all:state=done:app=agy"
        _write_tty(self.panes["sessA:win1"]["pane_tty"], _dcs_osc(tok_hid_all))
        self.assertIn(_raw_osc(tok_hid_all), client_a.drain(0.3))
        self.assertNotIn(_raw_osc(tok_hid_all), client_b.drain(0.3))

    def test_route_b_direct_client_tty_hidden_window_and_linked_window(self) -> None:
        client_a = self._attach("sessA")
        client_b = self._attach("sessB")
        self._tmux("set-option", "-g", "allow-passthrough", "off")

        win_id = self.panes["sessA:win1"]["window_id"]
        ttys = self._resolve_client_ttys_for_window(win_id)
        self.assertEqual(ttys, [client_a.slave_tty])

        tok = "id=tmux-ai-status/p0/route-b:state=done:app=agy"
        for ctty in ttys:
            _write_tty(ctty, _raw_osc(tok))
        self.assertIn(_raw_osc(tok), client_a.drain(0.3))
        self.assertNotIn(_raw_osc(tok), client_b.drain(0.3))

        # Linked window delivers to both Session A and Session B clients (deduplicated)
        self._tmux("link-window", "-d", "-s", f"sessA:{win_id}", "-t", "sessB")
        linked_ttys = self._resolve_client_ttys_for_window(win_id)
        self.assertEqual(sorted(linked_ttys), sorted([client_a.slave_tty, client_b.slave_tty]))
        tok_linked = "id=tmux-ai-status/p0/route-b-linked:state=done:app=agy"
        for ctty in linked_ttys:
            _write_tty(ctty, _raw_osc(tok_linked))
        self.assertIn(_raw_osc(tok_linked), client_a.drain(0.3))
        self.assertIn(_raw_osc(tok_linked), client_b.drain(0.3))

    def test_rejection_paths_detached_control_mode_and_nested_tmux(self) -> None:
        # Detached session returns zero clients
        det_win = self.panes["sessDetached:winD"]["window_id"]
        self.assertEqual(self._resolve_client_ttys_for_window(det_win), [])

        # Control mode (-CC) client is flagged with client_control_mode == 1 and excluded
        self._attach("sessDetached", control_mode=True)
        raw_clients = self._tmux(
            "list-clients", "-t", self.panes["sessDetached:winD"]["session_id"],
            "-F", "#{client_tty}\t#{client_control_mode}",
        ).stdout.strip().splitlines()
        self.assertTrue(any(line.endswith("\t1") for line in raw_clients))
        self.assertEqual(self._resolve_client_ttys_for_window(det_win), [])

        # Nested tmux client exposes client_termtype starting with 'tmux'
        inner_socket = f"{self.socket_name}_inner"
        try:
            subprocess.run(
                ["tmux", "-L", inner_socket, "-f", "/dev/null", "new-session", "-d", "-s", "inn", "sleep 60"],
                check=True, capture_output=True, timeout=5,
            )
            self._tmux(
                "new-window", "-d", "-t", "sessA",
                f"env -u TMUX -u TMUX_PANE tmux -L {inner_socket} attach -t inn",
            )
            time.sleep(0.5)
            inner_clients = subprocess.run(
                ["tmux", "-L", inner_socket, "list-clients", "-F", "#{client_termtype}"],
                check=True, capture_output=True, text=True, timeout=5,
            ).stdout.strip().splitlines()
            self.assertTrue(any(term.startswith("tmux") for term in inner_clients))
        finally:
            subprocess.run(["tmux", "-L", inner_socket, "kill-server"], capture_output=True)

    def test_indexed_hooks_preserve_existing_user_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hook_log = Path(td) / "hooks.log"
            self._tmux("set-hook", "-g", "client-attached[0]", f"run-shell 'echo user >> {hook_log}'")
            self._tmux("set-hook", "-g", "pane-exited[99]", f"run-shell 'echo exited:#{{hook_pane}} >> {hook_log}'")
            self._tmux("set-hook", "-g", "client-attached[99]", f"run-shell 'echo plugin >> {hook_log}'")

            self._tmux("new-window", "-d", "-t", "sessA", "sleep 0.1")
            time.sleep(0.4)

            self._tmux("set-hook", "-gu", "client-attached[99]")
            hooks_out = self._tmux("show-hooks", "-g").stdout
            self.assertIn("client-attached[0]", hooks_out)
            self.assertNotIn("client-attached[99]", hooks_out)
            self.assertTrue(hook_log.exists())
            self.assertIn("exited:%", hook_log.read_text())


if __name__ == "__main__":
    unittest.main()
