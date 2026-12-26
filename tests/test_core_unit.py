import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from tmux_ai_status.core.aggregator import aggregate_window, render_window_badge
from tmux_ai_status.core.router import StatusRouter
from tmux_ai_status.core.state_machine import apply_event
from tmux_ai_status.core.service import SafeLogger, StatusService, handle_hook_fail_open
from tmux_ai_status.models import (
    ClientInfo,
    PaneContext,
    PaneRecord,
    STATE_BACKGROUND,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_WAITING,
    STATE_WORKING,
    StatusEvent,
)
from tmux_ai_status.providers.antigravity import AntigravityProvider
from tmux_ai_status.terminals.iterm2 import (
    TerminalTransportError,
    is_supported_direct_client,
    validate_local_tty,
    write_tty,
)
from tmux_ai_status.terminals.osc7501 import (
    encode_clear,
    encode_dcs_osc7501,
    encode_raw_osc7501,
    encode_title,
    namespace_id_for_server,
    osc_state_for_internal,
    task_id_for_pane,
    validate_task_id,
)


def _ctx(
    *,
    server_instance: str = "4092-1798157683",
    session_id: str = "$1",
    session_name: str = "ai",
    window_id: str = "@2",
    window_name: str = "agy",
    window_active: bool = False,
    pane_id: str = "%8",
    pane_tty: str = "/dev/ttys025",
) -> PaneContext:
    return PaneContext(
        socket_path="/tmp/tmux-501/default",
        server_instance=server_instance,
        session_id=session_id,
        session_name=session_name,
        window_id=window_id,
        window_name=window_name,
        window_active=window_active,
        pane_id=pane_id,
        pane_tty=pane_tty,
    )


class StateMachineTests(unittest.TestCase):
    def test_lifecycle_transitions_and_deduplication(self) -> None:
        ctx = _ctx()
        seq_ids = iter(["run-1", "run-2", "run-3"])
        next_run = lambda: next(seq_ids)
        fixed_now = lambda: "2026-12-25T15:00:00+08:00"

        # SessionStart -> idle
        ev_start = StatusEvent(provider="antigravity", app="agy", state=STATE_IDLE, event_name="SessionStart")
        rec1, emit1 = apply_event(None, ev_start, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit1)
        self.assertEqual(rec1.state, STATE_IDLE)
        self.assertEqual(rec1.sequence, 1)
        self.assertFalse(rec1.unread)

        # First PreInvocation -> working (starts new run_id)
        ev_work = StatusEvent(provider="antigravity", app="agy", state=STATE_WORKING, event_name="PreInvocation")
        rec2, emit2 = apply_event(rec1, ev_work, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit2)
        self.assertEqual(rec2.state, STATE_WORKING)
        self.assertEqual(rec2.run_id, "run-2")
        self.assertEqual(rec2.sequence, 2)

        # Repeated PreInvocation in same run -> deduplicated (no emit, same run_id & sequence)
        rec3, emit3 = apply_event(rec2, ev_work, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertFalse(emit3)
        self.assertEqual(rec3.run_id, "run-2")
        self.assertEqual(rec3.sequence, 2)

        # Stop(done) -> transitions to done, keeps run-2, sets unread=True
        ev_done = StatusEvent(
            provider="antigravity", app="agy", state=STATE_DONE, event_name="Stop", reason="NO_TOOL_CALL", fully_idle=True
        )
        rec4, emit4 = apply_event(rec3, ev_done, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit4)
        self.assertEqual(rec4.state, STATE_DONE)
        self.assertEqual(rec4.run_id, "run-2")
        self.assertTrue(rec4.unread)
        self.assertEqual(rec4.sequence, 3)

        # Duplicate Stop(done) -> deduplicated
        rec5, emit5 = apply_event(rec4, ev_done, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertFalse(emit5)
        self.assertEqual(rec5.sequence, 3)

        # Next turn PreInvocation -> mints fresh run-3, resets unread
        rec6, emit6 = apply_event(rec5, ev_work, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit6)
        self.assertEqual(rec6.run_id, "run-3")
        self.assertFalse(rec6.unread)
        self.assertEqual(rec6.sequence, 4)

    def test_question_waiting_transitions_badge_and_preserves_run_id(self) -> None:
        ctx = _ctx()
        seq_ids = iter(["run-a", "run-b"])
        next_run = lambda: next(seq_ids)
        fixed_now = lambda: "2026-12-26T16:00:00+08:00"

        ev_work = StatusEvent(provider="antigravity", app="agy", state=STATE_WORKING, event_name="PreInvocation")
        rec1, emit1 = apply_event(None, ev_work, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit1)
        self.assertEqual(rec1.run_id, "run-a")
        self.assertEqual(render_window_badge(aggregate_window("$1", "@2", "agy", [rec1])), "[…]")

        # Agent asks user a question -> waiting ([?]), unread=True, keeps run-a
        ev_ask = StatusEvent(
            provider="antigravity", app="agy", state=STATE_WAITING, event_name="PreToolUse", reason="ASK_QUESTION"
        )
        rec2, emit2 = apply_event(rec1, ev_ask, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit2)
        self.assertEqual(rec2.state, STATE_WAITING)
        self.assertEqual(rec2.run_id, "run-a")
        self.assertTrue(rec2.unread)
        self.assertEqual(render_window_badge(aggregate_window("$1", "@2", "agy", [rec2])), "[?]")

        # User answers -> PostToolUse transitions back to working ([…]), keeps run-a, unread=False
        ev_post = StatusEvent(provider="antigravity", app="agy", state=STATE_WORKING, event_name="PostToolUse")
        rec3, emit3 = apply_event(rec2, ev_post, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertTrue(emit3)
        self.assertEqual(rec3.state, STATE_WORKING)
        self.assertEqual(rec3.run_id, "run-a")
        self.assertFalse(rec3.unread)
        self.assertEqual(render_window_badge(aggregate_window("$1", "@2", "agy", [rec3])), "[…]")

        # Follow-up PreInvocation in same active turn is deduplicated without minting run-b
        rec4, emit4 = apply_event(rec3, ev_work, ctx, now_fn=fixed_now, run_id_fn=next_run)
        self.assertFalse(emit4)
        self.assertEqual(rec4.run_id, "run-a")
        self.assertEqual(rec4.sequence, rec3.sequence)

    def test_server_restart_discards_stale_record(self) -> None:
        old_ctx = _ctx(server_instance="100-1000")
        new_ctx = _ctx(server_instance="200-2000")
        ev = StatusEvent(provider="antigravity", app="agy", state=STATE_WORKING, event_name="PreInvocation")
        old_rec, _ = apply_event(None, ev, old_ctx)
        self.assertEqual(old_rec.sequence, 1)

        # Even with the same state/pane_id, a new server_instance must treat it as fresh.
        new_rec, should_emit = apply_event(old_rec, ev, new_ctx)
        self.assertTrue(should_emit)
        self.assertEqual(new_rec.server_instance, "200-2000")
        self.assertEqual(new_rec.sequence, 1)


class Osc7501CodecTests(unittest.TestCase):
    def test_task_id_and_namespace_format(self) -> None:
        tid = task_id_for_pane("4092-1798157683", "%20")
        self.assertEqual(tid, "tmux-ai-status/s4092-1798157683/pane-20")
        self.assertEqual(namespace_id_for_server("4092-1798157683"), "tmux-ai-status/s4092-1798157683")
        self.assertNotIn("%", tid)

    def test_task_id_validation_rejects_illegal_values(self) -> None:
        for bad in ["", "a/%20", "a/b c", "/".join(["x"] * 9), "a/" + "x" * 33, "a/" + "x" * 130]:
            with self.assertRaises(ValueError):
                validate_task_id(bad)

    def test_title_sanitization_and_utf8_truncation(self) -> None:
        # Strips ESC/BEL/newlines and truncates multi-byte UTF-8 safely without decode error.
        raw_title = "ai:\x1b[31m中文标题测试\x07\n" + ("汉" * 100)
        b64_val = encode_title(raw_title, max_bytes=30)
        decoded = base64.b64decode(b64_val).decode("utf-8")
        self.assertLessEqual(len(decoded.encode("utf-8")), 30)
        self.assertNotIn("\x1b", decoded)
        self.assertNotIn("\x07", decoded)
        self.assertNotIn("\n", decoded)

    def test_raw_vs_dcs_and_scoped_clear(self) -> None:
        tid = "tmux-ai-status/s1-2/pane-8"
        raw_pkt = encode_raw_osc7501(STATE_BACKGROUND, task_id=tid, app="agy", title="ai:agy")
        dcs_pkt = encode_dcs_osc7501(STATE_WAITING, task_id=tid, app="agy")
        self.assertTrue(raw_pkt.startswith(b"\x1b]7501;id=" + tid.encode() + b":state=working:app=agy:title="))
        self.assertTrue(raw_pkt.endswith(b"\x07"))
        self.assertTrue(dcs_pkt.startswith(b"\x1bPtmux;\x1b\x1b]7501;id=" + tid.encode() + b":state=blocked:app=agy"))
        self.assertTrue(dcs_pkt.endswith(b"\x07\x1b\\"))

        self.assertEqual(osc_state_for_internal(STATE_BACKGROUND), "working")
        self.assertEqual(osc_state_for_internal(STATE_WAITING), "blocked")

        # Scoped clear always carries an explicit ID.
        clr = encode_clear(tid)
        self.assertEqual(clr, b"\x1b]7501;id=" + tid.encode() + b":state=clear\x07")
        with self.assertRaises(ValueError):
            encode_clear("")


class Iterm2DriverAndRouterTests(unittest.TestCase):
    def test_tty_validation_rejects_bad_paths_and_regular_files(self) -> None:
        for bad in ["", "/tmp/not-a-tty", "/dev/null", "/dev/ttys000/../etc/passwd"]:
            with self.assertRaises(TerminalTransportError):
                validate_local_tty(bad)
        with tempfile.NamedTemporaryFile() as tmp:
            with self.assertRaises(TerminalTransportError):
                validate_local_tty(tmp.name)

    def test_direct_client_eligibility_rules(self) -> None:
        self.assertEqual(
            is_supported_direct_client(ClientInfo("/dev/ttys000", "$1", "ai", False, "xterm-256color", "iTerm2 3.7.10")),
            (True, "iterm2"),
        )
        self.assertEqual(
            is_supported_direct_client(ClientInfo("/dev/ttys001", "$1", "ai", True, "xterm-256color", "iTerm2 3.7.10")),
            (False, "control_mode"),
        )
        self.assertEqual(
            is_supported_direct_client(ClientInfo("/dev/ttys002", "$1", "ai", False, "tmux-256color", "tmux 3.6a")),
            (False, "nested_multiplexer"),
        )
        self.assertEqual(
            is_supported_direct_client(ClientInfo("/dev/ttys003", "$1", "ai", False, "xterm-256color", "")),
            (False, "unsupported_termtype"),
        )

    def test_write_tty_retries_eagain_and_partial_writes(self) -> None:
        writes = []
        calls = {"n": 0}

        def fake_write(fd, buf):
            calls["n"] += 1
            if calls["n"] == 1:
                raise BlockingIOError(35, "EAGAIN")
            chunk = bytes(buf[:4])
            writes.append(chunk)
            return len(chunk)

        with patch("tmux_ai_status.terminals.iterm2.validate_local_tty"), \
                patch("os.open", return_value=99), \
                patch("os.write", side_effect=fake_write), \
                patch("os.close") as mock_close, \
                patch("time.sleep"):
            sent = write_tty("/dev/ttys000", b"abcdefgh", timeout=0.5)
            self.assertEqual(sent, 8)
            self.assertEqual(b"".join(writes), b"abcdefgh")
            mock_close.assert_called_once_with(99)

    def test_router_route_b_and_route_c_fallback_constraints(self) -> None:
        tmux = MagicMock()
        tmux.list_sessions_for_window.return_value = ["$1", "$2"]
        tmux.list_clients_for_session.side_effect = [
            [
                ClientInfo("/dev/ttys000", "$1", "ai", False, "xterm-256color", "iTerm2 3.7.10"),
                ClientInfo("/dev/ttys009", "$1", "ai", True, "xterm-256color", "iTerm2 3.7.10"),
            ],
            [
                # Duplicate client TTY across linked sessions should be deduplicated
                ClientInfo("/dev/ttys000", "$2", "other", False, "xterm-256color", "iTerm2 3.7.10"),
                ClientInfo("/dev/ttys008", "$2", "other", False, "tmux-256color", "tmux 3.6a"),
            ],
        ]
        sent = []
        router = StatusRouter(tmux, route_mode="auto", tty_writer=lambda t, p: (sent.append((t, p)), len(p))[1])
        ctx = _ctx(window_active=False)
        rec, _ = apply_event(
            None,
            StatusEvent(provider="antigravity", app="agy", state=STATE_DONE, event_name="Stop"),
            ctx,
        )
        report = router.route_record(ctx, rec)
        self.assertEqual(report.targets_found, 3)
        self.assertEqual(report.sent_count, 1)
        self.assertEqual(len(report.skipped), 2)
        self.assertEqual(sent[0][0], "/dev/ttys000")
        self.assertTrue(sent[0][1].startswith(b"\x1b]7501;"))  # Raw OSC, NOT DCS

        # Route C fallback MUST NOT fire for hidden pane when allow-passthrough is 'on'
        tmux2 = MagicMock()
        tmux2.list_sessions_for_window.return_value = ["$1"]
        tmux2.list_clients_for_session.return_value = [
            ClientInfo("/dev/ttys003", "$1", "ai", False, "xterm-256color", "")
        ]
        tmux2.get_allow_passthrough.return_value = "on"
        sent2 = []
        router2 = StatusRouter(tmux2, route_mode="auto", tty_writer=lambda t, p: (sent2.append((t, p)), len(p))[1])
        rep_hidden = router2.route_record(_ctx(window_active=False), rec)
        self.assertEqual(rep_hidden.sent_count, 0)
        self.assertEqual(sent2, [])

        # Route C fallback DOES fire for visible pane when allow-passthrough is 'on'
        rep_vis = router2.route_record(_ctx(window_active=True), rec)
        self.assertEqual(rep_vis.sent_count, 1)
        self.assertEqual(sent2[0][0], "/dev/ttys025")
        self.assertTrue(sent2[0][1].startswith(b"\x1bPtmux;"))  # DCS wrapped for pane TTY


class ProviderAndPrivacyTests(unittest.TestCase):
    def test_agy_provider_mapping_and_subagent_filter(self) -> None:
        provider = AntigravityProvider(check_legacy_fn=lambda: False)
        self.assertEqual(provider.parse_hook({"hookEventName": "SessionStart"}).state, STATE_IDLE)
        self.assertEqual(provider.parse_hook({"hookEventName": "PreInvocation"}).state, STATE_WORKING)
        ev_ask = provider.parse_hook({
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "toolu_01", "name": "ask_question", "args": {"questions": []}},
        })
        self.assertIsNotNone(ev_ask)
        self.assertEqual(ev_ask.state, STATE_WAITING)
        self.assertEqual(ev_ask.reason, "ASK_QUESTION")
        self.assertEqual(provider.hook_response({"hookEventName": "PreToolUse"}), {})

        ev_answered = provider.parse_hook({
            "hookEventName": "PostToolUse",
            "toolCall": {"id": "toolu_01", "name": "ask_question", "args": {"questions": []}},
        })
        self.assertIsNotNone(ev_answered)
        self.assertEqual(ev_answered.state, STATE_WORKING)
        self.assertEqual(provider.hook_response({"hookEventName": "PostToolUse"}), {})

        # Non-question tools must never falsely trigger WAITING on PreToolUse
        self.assertIsNone(
            provider.parse_hook({
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "toolu_02", "name": "run_command", "args": {}},
            })
        )
        self.assertIsNone(
            provider.parse_hook({
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "toolu_02", "name": "run_command", "args": {}},
            })
        )
        # Subagent tool calls must also be ignored
        self.assertIsNone(
            provider.parse_hook({
                "hookEventName": "PreToolUse",
                "rootConversationId": "root",
                "conversationId": "sub",
                "toolCall": {"id": "toolu_03", "name": "ask_question", "args": {}},
            })
        )
        self.assertEqual(
            provider.parse_hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}).state,
            STATE_DONE,
        )
        self.assertEqual(
            provider.parse_hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}).state,
            STATE_BACKGROUND,
        )
        self.assertEqual(
            provider.parse_hook({"hookEventName": "Stop", "terminationReason": "MAX_TOKENS", "fullyIdle": True}).state,
            STATE_ERROR,
        )
        self.assertIsNone(
            provider.parse_hook({
                "hookEventName": "Stop",
                "rootConversationId": "root",
                "conversationId": "sub",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            })
        )

    def test_log_privacy_never_records_prompts_or_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "status.log"
            logger = SafeLogger(log_file)
            payload = {
                "hookEventName": "Stop",
                "terminationReason": "SECRET_PROMPT_TOKEN_XYZ_NOT_VALID",
                "fullyIdle": True,
                "prompt": "SECRET_PROMPT_TOKEN_XYZ",
                "transcript": "SECRET_TRANSCRIPT_ABC",
                "error": "SECRET_ERROR_BODY_123",
            }
            resp = handle_hook_fail_open(
                "antigravity",
                payload,
                env={"TMUX": "/nonexistent/tmux,1,0", "TMUX_PANE": "%99"},
                logger=logger,
                provider=AntigravityProvider(check_legacy_fn=lambda: False),
            )
            self.assertEqual(resp, {"decision": "stop"})
            log_text = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
            for secret in ("SECRET_PROMPT_TOKEN_XYZ", "SECRET_TRANSCRIPT_ABC", "SECRET_ERROR_BODY_123"):
                self.assertNotIn(secret, log_text)


if __name__ == "__main__":
    unittest.main()
