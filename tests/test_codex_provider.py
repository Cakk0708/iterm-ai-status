"""Unit and bundle tests for the OpenAI Codex CLI provider adapter and hooks manager."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tmux_ai_status.core.service import handle_hook_fail_open
from tmux_ai_status.models import (
    ClientInfo,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_WAITING,
    STATE_WORKING,
)
from tmux_ai_status.providers.base import get_provider
from tmux_ai_status.providers.codex import (
    CODEX_MANAGED_EVENTS,
    CodexProvider,
    codex_hooks_status,
    install_codex_hooks,
    uninstall_codex_hooks,
)
from tmux_ai_status.tmux.client import PROVIDER_SESSION_OPTION, PaneRuntimeInfo


class CodexProviderUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = CodexProvider()

    def test_provider_registered_under_codex_and_alias(self) -> None:
        self.assertIsInstance(get_provider("codex"), CodexProvider)
        self.assertIsInstance(get_provider("codex-cli"), CodexProvider)

    def test_lifecycle_event_mapping(self) -> None:
        ev_start = self.provider.parse_hook({"hook_event_name": "SessionStart", "agent_type": "main"})
        self.assertIsNotNone(ev_start)
        self.assertEqual(ev_start.state, STATE_IDLE)
        self.assertEqual(ev_start.app, "codex")

        ev_prompt = self.provider.parse_hook(
            {
                "hook_event_name": "UserPromptSubmit",
                "cwd": "/tmp/demo-app",
                "prompt": "重构登录鉴权中间件",
            }
        )
        self.assertIsNotNone(ev_prompt)
        self.assertEqual(ev_prompt.state, STATE_WORKING)
        self.assertEqual(ev_prompt.task_label, "重构登录鉴权中间件")
        self.assertEqual(ev_prompt.summary_context["project"], "demo-app")
        self.assertEqual(ev_prompt.summary_context["latest_input"], "重构登录鉴权中间件")

        ev_ask = self.provider.parse_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "request_user_input"}
        )
        self.assertIsNotNone(ev_ask)
        self.assertEqual(ev_ask.state, STATE_WAITING)
        self.assertEqual(ev_ask.reason, "ASK_QUESTION")

        self.assertIsNone(
            self.provider.parse_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "request_user_input",
                    "review_only": True,
                }
            )
        )

        ev_pre_bash = self.provider.parse_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
        self.assertIsNotNone(ev_pre_bash)
        self.assertEqual(ev_pre_bash.state, STATE_WORKING)

        ev_perm = self.provider.parse_hook({"hook_event_name": "PermissionRequest", "tool_name": "Bash"})
        self.assertIsNotNone(ev_perm)
        self.assertEqual(ev_perm.state, STATE_WAITING)
        self.assertEqual(ev_perm.reason, "PERMISSION_REQUEST")

        ev_post = self.provider.parse_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash"})
        self.assertIsNotNone(ev_post)
        self.assertEqual(ev_post.state, STATE_WORKING)

        ev_notif_perm = self.provider.parse_hook(
            {"hook_event_name": "Notification", "notification_type": "permission_prompt"}
        )
        self.assertIsNotNone(ev_notif_perm)
        self.assertEqual(ev_notif_perm.state, STATE_WAITING)

        ev_notif_other = self.provider.parse_hook(
            {"hook_event_name": "Notification", "notification_type": "auth_success"}
        )
        self.assertIsNone(ev_notif_other)

        ev_interrupt = self.provider.parse_hook({"hook_event_name": "Interrupt"})
        self.assertIsNotNone(ev_interrupt)
        self.assertEqual(ev_interrupt.state, STATE_IDLE)
        self.assertEqual(ev_interrupt.reason, "USER_INTERRUPTED")

        ev_stop = self.provider.parse_hook(
            {"hook_event_name": "Stop", "last_assistant_message": "Done."}
        )
        self.assertIsNotNone(ev_stop)
        self.assertEqual(ev_stop.state, STATE_DONE)

        ev_err = self.provider.parse_hook({"hook_event_name": "Stop", "error": "rate_limit"})
        self.assertIsNotNone(ev_err)
        self.assertEqual(ev_err.state, STATE_ERROR)

        ev_end = self.provider.parse_hook({"hook_event_name": "SessionEnd"})
        self.assertIsNotNone(ev_end)
        self.assertEqual(ev_end.state, STATE_IDLE)

    def test_subagent_events_are_ignored(self) -> None:
        self.assertIsNone(self.provider.parse_hook({"hook_event_name": "SubagentStart"}))
        self.assertIsNone(self.provider.parse_hook({"hook_event_name": "SubagentStop"}))
        self.assertIsNone(
            self.provider.parse_hook({"hook_event_name": "Stop", "is_subagent": True})
        )
        self.assertIsNone(
            self.provider.parse_hook(
                {
                    "hook_event_name": "Stop",
                    "session_id": "sub-1",
                    "parent_session_id": "root-1",
                }
            )
        )
        self.assertIsNone(
            self.provider.parse_hook({"hook_event_name": "SessionStart", "agent_type": "subagent"})
        )

    def test_reads_codex_transcript_and_filters_system_boilerplate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "session.jsonl"
            lines = [
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "<environment_context>\nos: macos\n</environment_context>"},
                                {"type": "input_text", "text": "# AGENTS.md instructions"},
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "给 Codex CLI 增加状态栏支持"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "好的"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "继续补充单元测试"}],
                        },
                    }
                ),
            ]
            transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

            ev = self.provider.parse_hook(
                {
                    "hook_event_name": "Stop",
                    "cwd": "/tmp/iterm-ai-status",
                    "transcript_path": str(transcript),
                }
            )
            self.assertIsNotNone(ev)
            self.assertEqual(ev.summary_context["project"], "iterm-ai-status")
            self.assertEqual(
                ev.summary_context["history_inputs"],
                ["给 Codex CLI 增加状态栏支持", "继续补充单元测试"],
            )

    def test_fail_open_outside_tmux_returns_empty_json(self) -> None:
        resp = handle_hook_fail_open(
            "codex",
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi"},
            env={},
        )
        self.assertEqual(resp, {})

    def test_resolve_pane_id_handles_stale_daemon_pane_and_multi_window_pinning(self) -> None:
        class FakeTmux:
            def __init__(self) -> None:
                self.options: dict[tuple[str, str], str] = {}
                self.active_pane = "%27"
                self.attached_sessions = ["$0"]

            def list_pane_details(self):
                return [
                    PaneRuntimeInfo("%13", "$0", "@0", self.active_pane == "%13", True, "agy", "/tmp/proj", self.options.get(("%13", PROVIDER_SESSION_OPTION), "")),
                    PaneRuntimeInfo("%27", "$0", "@26", self.active_pane == "%27", True, "codex", "/tmp/proj", self.options.get(("%27", PROVIDER_SESSION_OPTION), "")),
                    PaneRuntimeInfo("%28", "$0", "@27", self.active_pane == "%28", True, "codex", "/tmp/proj", self.options.get(("%28", PROVIDER_SESSION_OPTION), "")),
                ]

            def list_all_clients(self):
                return [ClientInfo(tty="/dev/ttys012", session_id=s, session_name="proj", control_mode=False) for s in self.attached_sessions]

            def set_pane_option(self, pane_id: str, option: str, value: str) -> None:
                self.options[(pane_id, option)] = value

            def unset_pane_option(self, pane_id: str, option: str) -> None:
                self.options.pop((pane_id, option), None)

        fake = FakeTmux()

        # Window 2 (%27) is active; daemon passes stale TMUX_PANE=%18.
        p1 = self.provider.resolve_pane_id(
            fake,
            "%18",
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-A", "cwd": "/tmp/proj"},
        )
        self.assertEqual(p1, "%27")
        self.assertEqual(fake.options[("%27", PROVIDER_SESSION_OPTION)], "codex:sess-A")

        # User switches to Window 3 (%28) and submits another Codex prompt in the same cwd.
        fake.active_pane = "%28"
        p2 = self.provider.resolve_pane_id(
            fake,
            "%18",
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-B", "cwd": "/tmp/proj"},
        )
        self.assertEqual(p2, "%28")
        self.assertEqual(fake.options[("%28", PROVIDER_SESSION_OPTION)], "codex:sess-B")

        # User switches back to Window 0 (%13 agy); both Codex sessions finish in background!
        fake.active_pane = "%13"
        stop_a = self.provider.resolve_pane_id(
            fake,
            "%18",
            {"hook_event_name": "Stop", "session_id": "sess-A", "cwd": "/tmp/proj"},
        )
        stop_b = self.provider.resolve_pane_id(
            fake,
            "%18",
            {"hook_event_name": "Stop", "session_id": "sess-B", "cwd": "/tmp/proj"},
        )
        self.assertEqual(stop_a, "%27")
        self.assertEqual(stop_b, "%28")


class CodexHooksInstallerTests(unittest.TestCase):
    def test_install_preserves_user_hooks_is_idempotent_and_uninstalls_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / ".codex"
            hooks_file = codex_home / "hooks.json"
            codex_home.mkdir(parents=True)

            existing = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "python3 /custom/guard.py"}],
                        }
                    ],
                    "Stop": [
                        {
                            "hooks": [{"type": "command", "command": "echo user-stop"}],
                        }
                    ],
                }
            }
            hooks_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")

            env = {"CODEX_HOME": str(codex_home)}
            entry = codex_home / "hooks" / "tmux-ai-status" / "entrypoint.py"

            path1, events1, backup1 = install_codex_hooks(entrypoint_path=entry, env=env)
            self.assertEqual(path1, hooks_file)
            self.assertEqual(tuple(events1), CODEX_MANAGED_EVENTS)
            self.assertIsNotNone(backup1)
            self.assertTrue(backup1.exists())

            status = codex_hooks_status(env=env)
            self.assertTrue(status["installed"])
            self.assertEqual(set(status["installed_events"]), set(CODEX_MANAGED_EVENTS))

            # Idempotent re-install must not duplicate managed entries.
            install_codex_hooks(entrypoint_path=entry, env=env)
            after_reinstall = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(len(after_reinstall["hooks"]["Stop"]), 2)
            self.assertEqual(len(after_reinstall["hooks"]["PreToolUse"]), 2)
            self.assertEqual(
                after_reinstall["hooks"]["PreToolUse"][1]["matcher"],
                "request_user_input|AskUserQuestion|ask_user_question|ask_question",
            )
            self.assertEqual(after_reinstall["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 3)
            self.assertEqual(after_reinstall["hooks"]["Interrupt"][0]["hooks"][0]["timeout"], 3)
            self.assertEqual(after_reinstall["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"], 5)

            # Uninstall removes only managed entries, preserving all user hooks.
            _, removed, _ = uninstall_codex_hooks(env=env)
            self.assertEqual(removed, len(CODEX_MANAGED_EVENTS))
            after_uninstall = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(after_uninstall["hooks"]["PreToolUse"], existing["hooks"]["PreToolUse"])
            self.assertEqual(after_uninstall["hooks"]["Stop"], existing["hooks"]["Stop"])
            self.assertNotIn("UserPromptSubmit", after_uninstall["hooks"])
            self.assertFalse(codex_hooks_status(env=env)["installed"])

    def test_standalone_codex_bundle_runs_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle_dir = Path(tmp) / "codex-bundle"
            build_res = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "build_provider_bundle.py"),
                    "--provider",
                    "codex",
                    "--output",
                    str(bundle_dir),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Built Codex provider bundle", build_res.stdout)
            entrypoint = bundle_dir / "entrypoint.py"
            self.assertTrue(entrypoint.is_file())

            clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}
            proc = subprocess.run(
                [sys.executable, str(entrypoint), "--hook"],
                input=json.dumps({"hook_event_name": "Stop", "cwd": tmp}),
                capture_output=True,
                text=True,
                env=clean_env,
                cwd=tmp,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout.strip()), {})


if __name__ == "__main__":
    unittest.main()
