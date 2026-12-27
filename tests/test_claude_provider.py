import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tmux_ai_status.core.service import handle_hook_fail_open
from tmux_ai_status.providers.base import get_provider
from tmux_ai_status.providers.claude import (
    BASE_EVENTS, claude_bundle_dir, claude_hooks_status, install_claude_hooks, uninstall_claude_hooks,
)


class ClaudeTests(unittest.TestCase):
    def test_mapping_and_isolation(self):
        provider = get_provider("claude-code")
        for event, state in (
            ("SessionStart", "idle"), ("UserPromptSubmit", "working"),
            ("PermissionRequest", "waiting"), ("PostToolUse", "working"),
            ("PostToolUseFailure", "working"), ("Stop", "done"), ("StopFailure", "error"),
            ("Interrupt", "idle"), ("SessionEnd", "idle"),
        ):
            payload = {"hook_event_name": event, "session_id": "root"}
            self.assertEqual(provider.parse_hook(payload).state, state)
            self.assertIsNone(provider.parse_hook(dict(payload, agent_id="child")))
            self.assertEqual(handle_hook_fail_open("claude", payload, env={}), {})
        for event in ("SubagentStart", "SubagentStop", "TaskCompleted", "Notification", "PreToolUse"):
            self.assertIsNone(provider.parse_hook({"hook_event_name": event}))
        question = provider.parse_hook({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"})
        self.assertEqual(question.state, "waiting")
        prompt = provider.parse_hook({"hook_event_name": "UserPromptSubmit", "prompt": "任务", "cwd": "/tmp/demo"})
        self.assertEqual(prompt.summary_context, {"project": "demo", "latest_input": "任务"})

    def test_versions_and_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": tmp}):
            settings = Path(tmp) / "settings.json"
            original = {"model": "custom", "hooks": {"Stop": [{"hooks": [
                {"command": "echo keep", "type": "command"}]}], "Notification": []}}
            settings.write_text(json.dumps(original))
            for version, extra in (("2.1.7", []), ("2.1.78", ["StopFailure"]),
                                   ("2.1.335", ["StopFailure", "Interrupt"]), ("", [])):
                path, events, backup = install_claude_hooks(version=version)
                self.assertEqual(path, settings)
                self.assertTrue(backup.exists())
                self.assertEqual(events, list(BASE_EVENTS) + extra)
                self.assertCountEqual(claude_hooks_status()["installed_events"], events)
                hooks = json.loads(path.read_text())["hooks"]
                self.assertEqual(len(hooks["Stop"]), 2)
                self.assertEqual(hooks["PreToolUse"][0]["matcher"], "^AskUserQuestion$")
            self.assertEqual(uninstall_claude_hooks()[1], len(BASE_EVENTS))
            self.assertEqual(json.loads(settings.read_text()), original)
            settings.write_text("{invalid")
            with self.assertRaises(ValueError):
                install_claude_hooks(version="2.1.7")
            self.assertEqual(settings.read_text(), "{invalid")

    @unittest.skipUnless(shutil.which("tmux"), "tmux required")
    def test_isolated_installer_bundle_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "claude config"
            socket = str(Path(tmp) / "s")
            notifier_cfg = Path(tmp) / "no-notifier.json"
            notifier_cfg.write_text('{"enabled":false,"mode":"silent"}', encoding="utf-8")
            env = {
                "PATH": os.environ["PATH"],
                "HOME": tmp,
                "CLAUDE_CONFIG_DIR": str(config),
                "TMUX_AI_STATUS_NOTIFIER_CONFIG": str(notifier_cfg),
                "TMUX_AI_STATUS_LOG": str(Path(tmp) / "hooks.log"),
            }
            def run(*args, payload=None):
                return subprocess.run(args, input=json.dumps(payload), env=env, cwd=tmp, text=True,
                                      capture_output=True, check=True, timeout=15).stdout
            run("tmux", "-S", socket, "-f", "/dev/null", "new", "-ds", "demo", "-n", "manual", "sleep 60")
            try:
                run(str(ROOT / "scripts/install.sh"), "--provider", "claude", "--socket", socket,
                    "--session-title", "--pane-titles")
                env.update(TMUX=socket + ",0,0", TMUX_PANE="%0")
                with patch.dict(os.environ, env):
                    entry = str(claude_bundle_dir() / "entrypoint.py")
                for event, expected in (("UserPromptSubmit", "[…]"), ("PermissionRequest", "[?]"),
                                        ("PostToolUse", "[…]"), ("Stop", "[✓]"), ("SessionEnd", "")):
                    response = run(sys.executable, entry, "--hook",
                                   payload={"hook_event_name": event, "prompt": "private input"})
                    self.assertEqual(json.loads(response), {})
                    status = run("tmux", "-u", "-S", socket, "display-message", "-p",
                                 "#{@ai_session_status}|#{@ai_pane_status}|#{window_name}|#{@ai_status_record}")
                    self.assertEqual(status.split("|")[:3], [expected, "claude " + expected if expected else "", "manual"])
                    self.assertNotIn("private input", status)
                run(str(ROOT / "scripts/uninstall.sh"), "--provider", "claude", "--socket", socket, "--clear-state")
                self.assertFalse(Path(entry).exists())
                self.assertFalse(json.loads((config / "settings.json").read_text())["hooks"])
                self.assertEqual(run("tmux", "-S", socket, "show", "-gv", "set-titles").strip(), "off")
            finally:
                run("tmux", "-S", socket, "kill-server")
