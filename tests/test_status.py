import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "scripts" / "status.py"
spec = importlib.util.spec_from_file_location("status", path)
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


class StatusTests(unittest.TestCase):
    def test_packet(self):
        self.assertEqual(
            status.osc_packet("working"),
            b"\033Ptmux;\033\033]7501;state=working:app=agy\007\033\\",
        )

    def test_states(self):
        self.assertEqual(status.status_for_event({"hookEventName": "SessionStart"}), "idle")
        self.assertEqual(status.status_for_event({"hookEventName": "PreInvocation"}), "working")
        self.assertEqual(
            status.status_for_event({
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "toolu_1", "name": "ask_question", "args": {}},
            }),
            "blocked",
        )
        self.assertEqual(
            status.status_for_event({
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "toolu_1", "name": "ask_question", "args": {}},
            }),
            "working",
        )
        self.assertIsNone(
            status.status_for_event({
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "toolu_2", "name": "run_command", "args": {}},
            })
        )
        for reason, fully_idle, expected in [
            ("NO_TOOL_CALL", True, "done"),
            ("NO_TOOL_CALL", False, "working"),
            ("USER_CANCELED", True, "idle"),
            ("ERROR", True, "error"),
            ("MAX_INVOCATIONS", True, "error"),
        ]:
            self.assertEqual(status.status_for_event({
                "hookEventName": "Stop",
                "terminationReason": reason,
                "fullyIdle": fully_idle,
            }), expected)

    def test_ignore_subagents(self):
        self.assertIsNone(status.status_for_event({
            "hookEventName": "Stop",
            "rootConversationId": "root",
            "conversationId": "child",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }))

    def test_hook_valid_json_and_routes(self):
        payload = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux,1,0", "TMUX_PANE": "%20"}), \
                patch.object(status, "legacy_enabled", return_value=False), \
                patch.object(status, "emit", return_value="%20") as emit, \
                patch.object(status, "log"), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(io.StringIO()) as output:
            status.hook()
            emit.assert_called_once_with("done")
            self.assertEqual(json.loads(output.getvalue()), {"decision": "stop"})

    def test_legacy_prevents_duplicate_reports(self):
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux,1,0", "TMUX_PANE": "%20"}), \
                patch.object(status, "legacy_enabled", return_value=True), \
                patch.object(status, "emit") as emit, \
                patch("sys.stdin", io.StringIO('{"hookEventName":"PreInvocation"}')), \
                redirect_stdout(io.StringIO()) as output:
            status.hook()
            emit.assert_not_called()
            self.assertEqual(json.loads(output.getvalue()), {})

    def test_legacy_migration_preserves_other_hooks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "hooks.json"
            legacy_script = root / "agy-iterm-status.py"
            existing = {
                status.LEGACY_GROUP: {event: [{"command": f"python3 {legacy_script} --hook"}]
                                      for event in status.EVENTS},
                "unrelated": {"enabled": True},
            }
            path.write_text(json.dumps(existing))
            with patch.object(status, "LEGACY_FILE", path), \
                    patch.object(status, "LEGACY_SCRIPT", legacy_script), \
                    redirect_stdout(io.StringIO()):
                self.assertTrue(status.legacy_enabled())
                status.set_legacy_enabled(False)
                updated = json.loads(path.read_text())
                self.assertFalse(updated[status.LEGACY_GROUP]["enabled"])
                self.assertEqual(updated["unrelated"], existing["unrelated"])
                self.assertFalse(status.legacy_enabled())
                status.set_legacy_enabled(True)
                self.assertTrue(status.legacy_enabled())
                self.assertEqual(len(list(root.glob("hooks.json.bak-*"))), 2)


if __name__ == "__main__":
    unittest.main()
