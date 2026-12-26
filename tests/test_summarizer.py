import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if __package__:
    from ._notification_guard import isolate_notifications
else:
    from _notification_guard import isolate_notifications

from tmux_ai_status.core.service import SafeLogger, StatusService
from tmux_ai_status.core.state_store import TmuxPaneStateStore
from tmux_ai_status.core.summarizer import (
    SUMMARY_INPUT_HASH_OPTION,
    SUMMARY_RUN_OPTION,
    SummarizerConfig,
    build_summary_messages,
    compute_summary_fingerprint,
    execute_summary_job,
    init_summarizer_config,
    load_summarizer_config,
    request_llm_summary,
    sanitize_summary_title,
)
from tmux_ai_status.providers.antigravity import AntigravityProvider
from tmux_ai_status.providers.claude import ClaudeProvider
from tmux_ai_status.tmux.client import TmuxClient


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SummarizerUnitTests(unittest.TestCase):
    def test_config_init_permissions_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "conf" / "summarizer.json"
            path, created = init_summarizer_config(cfg_path, api_key="sk-test-secret", enabled=True)
            self.assertTrue(created)
            self.assertEqual(path, cfg_path)
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

            # Second init without force must NOT overwrite existing key
            _, created2 = init_summarizer_config(cfg_path, api_key="", enabled=False)
            self.assertFalse(created2)

            loaded = load_summarizer_config(cfg_path, env={})
            self.assertTrue(loaded.is_ready)
            self.assertEqual(loaded.provider, "deepseek")
            self.assertEqual(loaded.model, "deepseek-chat")
            self.assertEqual(loaded.max_chars, 8)
            self.assertEqual(loaded.api_key, "sk-test-secret")

    def test_sanitize_summary_title_enforces_8_char_limit_and_clean_text(self) -> None:
        self.assertEqual(sanitize_summary_title("「接入DeepSeek」\n补充说明", max_chars=8), "接入DeepSe")
        self.assertEqual(sanitize_summary_title("标题：多店组织改造。", max_chars=8), "多店组织改造")
        self.assertEqual(sanitize_summary_title("`#状态栏去反显!`", max_chars=8), "状态栏去反显")
        self.assertEqual(sanitize_summary_title("状态栏去反显优化改造项目", max_chars=8), "状态栏去反显优化")
        self.assertIsNone(sanitize_summary_title("  \"\"  ", max_chars=8))

    def test_request_llm_summary_builds_context_and_parses_response(self) -> None:
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeHTTPResponse({"choices": [{"message": {"content": "「状态栏去反显」"}}]})

        cfg = SummarizerConfig(enabled=True, api_key="sk-secret-key", max_chars=8, timeout_seconds=5.0)
        ctx = {
            "project": "iterm-ai-status",
            "current_window_name": "重构状态同步",
            "conversation_title": "Fix bell highlight",
            "history_inputs": ["修复后台窗口不更新的问题"],
            "latest_input": "已完成的将会改变 window 背景颜色，这是多余的",
        }
        title = request_llm_summary(ctx, cfg, urlopen_fn=fake_urlopen)
        self.assertEqual(title, "状态栏去反显")
        self.assertEqual(captured["url"], "https://api.deepseek.com/chat/completions")
        self.assertEqual(captured["auth"], "Bearer sk-secret-key")
        self.assertEqual(captured["body"]["model"], "deepseek-chat")
        self.assertIn("iterm-ai-status", captured["body"]["messages"][1]["content"])
        self.assertIn("重构状态同步", captured["body"]["messages"][1]["content"])

    def test_agy_provider_reads_transcript_history_for_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "transcript.jsonl"
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "content": "帮我重构多任务状态同步架构"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "content": "ignored"}),
                    json.dumps({"type": "USER_INPUT", "content": "现在进入 Phase 2"}),
                    json.dumps({"type": "USER_INPUT", "content": "是的，继续"}),
                ]),
                encoding="utf-8",
            )
            provider = AntigravityProvider(
                check_legacy_fn=lambda: False,
                fetch_title_fn=lambda _cid: "Refactor tmux status",
            )
            ev = provider.parse_hook({
                "hookEventName": "PreInvocation",
                "conversationId": "c1",
                "workspacePaths": ["/tmp/my-project"],
                "transcriptPath": str(tr),
                "lastUserInput": "是的，继续",
            })
            self.assertIsNotNone(ev.summary_context)
            self.assertEqual(ev.summary_context["project"], "my-project")
            self.assertEqual(ev.summary_context["conversation_title"], "Refactor tmux status")
            self.assertEqual(ev.summary_context["latest_input"], "是的，继续")
            self.assertIn("帮我重构多任务状态同步架构", ev.summary_context["history_inputs"])

    def test_agy_strips_user_request_tags_and_promotes_latest_from_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "transcript.jsonl"
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n实现登录接口\n</USER_REQUEST>"}),
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n顺便给登录接口补单元测试\n</USER_REQUEST>"}),
                ]),
                encoding="utf-8",
            )
            provider = AntigravityProvider(check_legacy_fn=lambda: False, fetch_title_fn=lambda _cid: None)
            # Even when payload omits lastUserInput, transcript's newest entry becomes latest_input
            ev = provider.parse_hook({
                "hookEventName": "PreInvocation",
                "workspacePaths": ["/tmp/demo"],
                "transcriptPath": str(tr),
            })
            self.assertEqual(ev.summary_context["latest_input"], "顺便给登录接口补单元测试")
            self.assertEqual(ev.summary_context["history_inputs"], ["实现登录接口"])

    def test_claude_provider_reads_transcript_history_for_second_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "claude.jsonl"
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"role": "user", "content": "排查鉴权失败问题"}}),
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "已定位"}}),
                    json.dumps({"type": "user", "message": {"role": "user", "content": "加上刷新令牌逻辑"}}),
                ]),
                encoding="utf-8",
            )
            provider = ClaudeProvider()
            ev = provider.parse_hook({
                "hook_event_name": "UserPromptSubmit",
                "cwd": "/tmp/auth-svc",
                "prompt": "加上刷新令牌逻辑",
                "transcript_path": str(tr),
            })
            self.assertEqual(ev.summary_context["latest_input"], "加上刷新令牌逻辑")
            self.assertEqual(ev.summary_context["history_inputs"], ["排查鉴权失败问题"])


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for isolated summarizer integration tests")
class SummarizerTmuxIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        isolate_notifications(self, self.tmpdir.name)
        self.socket_path = str(Path(self.tmpdir.name) / "tmux.sock")
        self.cfg_path = Path(self.tmpdir.name) / "summarizer.json"
        self.log_path = Path(self.tmpdir.name) / "status.log"
        init_summarizer_config(self.cfg_path, api_key="sk-fake-key", enabled=True)

        subprocess.run(
            ["tmux", "-S", self.socket_path, "-f", "/dev/null", "new-session", "-d", "-s", "ai", "-n", "zsh", "sleep 60"],
            check=True, capture_output=True, timeout=5,
        )
        subprocess.run(["tmux", "-S", self.socket_path, "set-option", "-gw", "automatic-rename", "off"], check=True)
        subprocess.run(["tmux", "-S", self.socket_path, "set-option", "-gw", "allow-rename", "off"], check=True)
        self.tmux = TmuxClient(self.socket_path)
        self.store = TmuxPaneStateStore(self.tmux, lock_dir=Path(self.tmpdir.name) / "locks")

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-S", self.socket_path, "kill-server"], capture_output=True)
        self.tmpdir.cleanup()

    def test_direct_display_skips_raw_truncation_spawns_once_per_run_and_renames(self) -> None:
        panes = self.tmux.list_all_panes()
        pane = panes[0]
        provider = AntigravityProvider(check_legacy_fn=lambda: False, fetch_title_fn=lambda _c: None)
        svc = StatusService(
            self.tmux,
            store=self.store,
            logger=SafeLogger(self.log_path),
            summarizer_config_path=self.cfg_path,
        )

        spawned_jobs = []

        def capture_spawn(**kwargs):
            # Write job file without launching real network subprocess; execute with mock HTTP below.
            job_file = Path(self.tmpdir.name) / f"job-{len(spawned_jobs)}.json"
            job_file.write_text(
                json.dumps({
                    "socket_path": kwargs["socket_path"],
                    "window_id": kwargs["window_id"],
                    "run_id": kwargs["run_id"],
                    "context": kwargs["context"],
                    "config_path": str(kwargs["config_path"]),
                }),
                encoding="utf-8",
            )
            spawned_jobs.append(job_file)
            return True

        with patch("tmux_ai_status.core.service.spawn_async_summary_worker", side_effect=capture_spawn):
            # Turn 1 PreInvocation #1: window stays 'zsh' (direct display, no raw truncation flash!)
            svc.handle_hook_payload(
                "antigravity",
                {"hookEventName": "PreInvocation", "lastUserInput": "帮我接入DeepSeek API自动总结窗口标题"},
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "zsh")
            self.assertEqual(len(spawned_jobs), 1)

            # Turn 1 PreInvocation #2 (same run_id): MUST NOT spawn a second LLM job!
            svc.handle_hook_payload(
                "antigravity",
                {"hookEventName": "PreInvocation", "lastUserInput": "帮我接入DeepSeek API自动总结窗口标题"},
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 1)

        # Execute the background summary job with mocked DeepSeek response -> renames directly!
        result = execute_summary_job(
            spawned_jobs[0],
            urlopen_fn=lambda req, timeout=0: _FakeHTTPResponse(
                {"choices": [{"message": {"content": "接入DS标题总结"}}]}
            ),
        )
        self.assertEqual(result, "接入DS标题总结")
        self.assertFalse(spawned_jobs[0].exists())  # temp job file deleted immediately
        self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "接入DS标题总结")

        # Verify manual rename is never overwritten by a later summary job
        self.tmux.rename_window(pane.window_id, "my-manual-win")
        manual_job = Path(self.tmpdir.name) / "manual-job.json"
        manual_job.write_text(
            json.dumps({
                "socket_path": self.socket_path,
                "window_id": pane.window_id,
                "run_id": "run-next",
                "context": {"latest_input": "新任务"},
                "config_path": str(self.cfg_path),
            }),
            encoding="utf-8",
        )
        res_manual = execute_summary_job(
            manual_job,
            urlopen_fn=lambda req, timeout=0: _FakeHTTPResponse(
                {"choices": [{"message": {"content": "新任务总结"}}]}
            ),
        )
        self.assertIsNone(res_manual)
        self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "my-manual-win")

        # Privacy: neither API key nor user prompt appears in log file
        log_text = self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""
        self.assertNotIn("sk-fake-key", log_text)
        self.assertNotIn("DeepSeek API自动总结", log_text)

    def test_second_turn_resummarizes_with_context_after_done_and_after_background(self) -> None:
        panes = self.tmux.list_all_panes()
        pane = panes[0]
        provider = AntigravityProvider(check_legacy_fn=lambda: False, fetch_title_fn=lambda _c: "Initial Title")
        svc = StatusService(
            self.tmux,
            store=self.store,
            logger=SafeLogger(self.log_path),
            summarizer_config_path=self.cfg_path,
        )

        tr = Path(self.tmpdir.name) / "transcript.jsonl"
        spawned_jobs = []

        def capture_spawn(**kwargs):
            job_file = Path(self.tmpdir.name) / f"turn-job-{len(spawned_jobs)}.json"
            job_file.write_text(
                json.dumps({
                    "socket_path": kwargs["socket_path"],
                    "window_id": kwargs["window_id"],
                    "run_id": kwargs["run_id"],
                    "input_hash": kwargs.get("input_hash", ""),
                    "context": kwargs["context"],
                    "config_path": str(kwargs["config_path"]),
                }),
                encoding="utf-8",
            )
            spawned_jobs.append(job_file)
            return True

        with patch("tmux_ai_status.core.service.spawn_async_summary_worker", side_effect=capture_spawn):
            # Turn 1
            tr.write_text(
                json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n实现状态栏徽章\n</USER_REQUEST>"}) + "\n",
                encoding="utf-8",
            )
            svc.handle_hook_payload(
                "antigravity",
                {
                    "hookEventName": "PreInvocation",
                    "transcriptPath": str(tr),
                    "lastUserInput": "实现状态栏徽章",
                },
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 1)
            res1 = execute_summary_job(
                spawned_jobs[0],
                urlopen_fn=lambda req, timeout=0: _FakeHTTPResponse(
                    {"choices": [{"message": {"content": "状态栏徽章"}}]}
                ),
            )
            self.assertEqual(res1, "状态栏徽章")
            self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "状态栏徽章")

            # Stop with same input must NOT spawn a duplicate summary job
            svc.handle_hook_payload(
                "antigravity",
                {
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "transcriptPath": str(tr),
                    "lastUserInput": "实现状态栏徽章",
                },
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 1)

            # Turn 2 after Stop(done): must spawn with Turn 1 history + Turn 2 input and update title
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n实现状态栏徽章\n</USER_REQUEST>"}),
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n增加多轮对话标题自动更新\n</USER_REQUEST>"}),
                ]) + "\n",
                encoding="utf-8",
            )
            svc.handle_hook_payload(
                "antigravity",
                {
                    "hookEventName": "PreInvocation",
                    "transcriptPath": str(tr),
                    "lastUserInput": "增加多轮对话标题自动更新",
                },
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 2)

            captured_prompt = {}

            def fake_turn2_llm(req, timeout=0):
                body = json.loads(req.data.decode("utf-8"))
                captured_prompt["user"] = body["messages"][1]["content"]
                return _FakeHTTPResponse({"choices": [{"message": {"content": "多轮标题更新"}}]})

            res2 = execute_summary_job(spawned_jobs[1], urlopen_fn=fake_turn2_llm)
            self.assertEqual(res2, "多轮标题更新")
            self.assertIn("实现状态栏徽章", captured_prompt["user"])
            self.assertIn("增加多轮对话标题自动更新", captured_prompt["user"])
            self.assertIn("状态栏徽章", captured_prompt["user"])
            self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "多轮标题更新")

            # Turn 2 ends with background task still running (fullyIdle=False -> same run_id on Turn 3!)
            svc.handle_hook_payload(
                "antigravity",
                {
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": False,
                    "transcriptPath": str(tr),
                    "lastUserInput": "增加多轮对话标题自动更新",
                },
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 2)

            # Turn 3 while still in STATE_BACKGROUND (same run_id, NEW input): MUST still re-summarize!
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n实现状态栏徽章\n</USER_REQUEST>"}),
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n增加多轮对话标题自动更新\n</USER_REQUEST>"}),
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n排查语音播报延迟问题\n</USER_REQUEST>"}),
                ]) + "\n",
                encoding="utf-8",
            )
            svc.handle_hook_payload(
                "antigravity",
                {
                    "hookEventName": "PreInvocation",
                    "transcriptPath": str(tr),
                    "lastUserInput": "排查语音播报延迟问题",
                },
                pane.pane_id,
                provider=provider,
            )
            self.assertEqual(len(spawned_jobs), 3)
            res3 = execute_summary_job(
                spawned_jobs[2],
                urlopen_fn=lambda req, timeout=0: _FakeHTTPResponse(
                    {"choices": [{"message": {"content": "排查播报延迟"}}]}
                ),
            )
            self.assertEqual(res3, "排查播报延迟")
            self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "排查播报延迟")

            # Privacy: only short hash is stored in tmux option, never raw prompt text
            stored_hash = self.tmux.get_window_option(pane.window_id, SUMMARY_INPUT_HASH_OPTION)
            self.assertEqual(stored_hash, compute_summary_fingerprint({"latest_input": "排查语音播报延迟问题"}))
            self.assertNotIn("语音播报", stored_hash or "")

            # Superseded older job must NOT overwrite newer turn's title
            stale_job = Path(self.tmpdir.name) / "stale-job.json"
            stale_job.write_text(
                json.dumps({
                    "socket_path": self.socket_path,
                    "window_id": pane.window_id,
                    "run_id": "run-old",
                    "input_hash": "0000000000000000",
                    "context": {"latest_input": "旧任务"},
                    "config_path": str(self.cfg_path),
                }),
                encoding="utf-8",
            )
            res_stale = execute_summary_job(
                stale_job,
                urlopen_fn=lambda req, timeout=0: _FakeHTTPResponse(
                    {"choices": [{"message": {"content": "旧任务标题"}}]}
                ),
            )
            self.assertIsNone(res_stale)
            self.assertEqual(self.tmux.get_pane_context(pane.pane_id).window_name, "排查播报延迟")


if __name__ == "__main__":
    unittest.main()
