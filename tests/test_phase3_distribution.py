import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class Phase3DistributionTests(unittest.TestCase):
    """Verify clean-environment packaging, TPM loading, idempotent install/uninstall, and portability."""

    def test_t17_no_hardcoded_developer_home_paths_in_tracked_sources(self) -> None:
        # Ensure no local username or absolute developer workspace path is bundled in source/scripts/manifests.
        forbidden = ("/Users/ly/", "/Users/ly\"", "297909899")
        roots = [
            REPO_ROOT / "src",
            REPO_ROOT / "providers",
            REPO_ROOT / "scripts",
            REPO_ROOT / "tmux-ai-status.tmux",
            REPO_ROOT / "plugin.json",
            REPO_ROOT / "hooks.json",
            REPO_ROOT / "pyproject.toml",
            REPO_ROOT / "README.md",
            REPO_ROOT / "README.zh-CN.md",
            REPO_ROOT / "CHANGELOG.md",
            REPO_ROOT / "docs" / "migration.md",
        ]
        for target in roots:
            files = [target] if target.is_file() else [p for p in target.rglob("*") if p.is_file()]
            for fpath in files:
                if "__pycache__" in fpath.parts or fpath.suffix in (".pyc", ".pyo"):
                    continue
                content = fpath.read_text(encoding="utf-8", errors="ignore")
                for token in forbidden:
                    self.assertNotIn(token, content, f"found forbidden local token {token!r} in {fpath}")

    def test_standalone_agy_provider_bundle_runs_outside_repo_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bundle_dir = Path(td) / "tmux-ai-status-antigravity"
            build_res = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "build_provider_bundle.py"), "--output", str(bundle_dir)],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertIn("Built AGY provider bundle", build_res.stdout)
            self.assertTrue((bundle_dir / "plugin.json").is_file())
            self.assertTrue((bundle_dir / "hooks.json").is_file())
            self.assertTrue((bundle_dir / "lib" / "tmux_ai_status" / "cli.py").is_file())

            # Execute entrypoint from bundle_dir with clean PYTHONPATH & HOME (zero dependency on repo).
            clean_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": td,
            }
            hook_res = subprocess.run(
                [sys.executable, "./scripts/entrypoint.py", "--hook"],
                cwd=str(bundle_dir),
                input=json.dumps({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}),
                capture_output=True,
                text=True,
                env=clean_env,
                check=True,
                timeout=5,
            )
            self.assertEqual(json.loads(hook_res.stdout), {"decision": "stop"})

            if shutil.which("agy"):
                val_res = subprocess.run(
                    ["agy", "plugin", "validate", "--strict", str(bundle_dir)],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                self.assertIn("Validation passed", val_res.stdout)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is required for TPM & install script tests")
    def test_tpm_entrypoint_and_install_uninstall_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock = str(Path(td) / "tmux.sock")
            env = os.environ.copy()
            env.update(HOME=td, TMUX_AI_STATUS_SOCKET=sock,
                       TMUX_AI_STATUS_NOTIFIER_CONFIG=str(Path(td) / "no-notifier.json"),
                       TMUX_AI_STATUS_LOG=str(Path(td) / "hooks.log"))
            env.pop("TMUX", None)
            env.pop("TMUX_PANE", None)
            try:
                subprocess.run(
                    ["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "clean", "sleep 60"],
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=5,
                )
                # Preserve existing user status-right, allow-passthrough, and [0] hook
                user_right = "#(continuum_save.sh) | %H:%M"
                subprocess.run(["tmux", "-S", sock, "set-option", "-g", "status-right", user_right], check=True)
                subprocess.run(["tmux", "-S", sock, "set-option", "-g", "allow-passthrough", "on"], check=True)
                subprocess.run(["tmux", "-S", sock, "set-hook", "-g", "client-attached[0]", "display-message keep"], check=True)
                subprocess.run(["tmux", "-S", sock, "set-option", "-g", "@ai-status-window-indicators", "on"], check=True)

                # Load TPM entrypoint twice (idempotent)
                for _ in range(2):
                    subprocess.run([str(REPO_ROOT / "tmux-ai-status.tmux")], env=env, check=True, timeout=10)

                hooks_g = subprocess.run(["tmux", "-S", sock, "show-hooks", "-g"], capture_output=True, text=True, check=True).stdout
                hooks_gw = subprocess.run(["tmux", "-S", sock, "show-hooks", "-gw"], capture_output=True, text=True, check=True).stdout
                self.assertIn("client-attached[0]", hooks_g)
                self.assertIn("client-attached[98]", hooks_g)
                self.assertIn("pane-exited[98]", hooks_gw)
                self.assertIn("pane-died[98]", hooks_gw)

                # Verify allow-passthrough was NOT widened to 'all' and status-right untouched
                pt = subprocess.run(["tmux", "-S", sock, "show-options", "-gv", "allow-passthrough"], capture_output=True, text=True, check=True).stdout.strip()
                sr = subprocess.run(["tmux", "-S", sock, "show-options", "-gv", "status-right"], capture_output=True, text=True, check=True).stdout.strip()
                wf = subprocess.run(["tmux", "-S", sock, "show-options", "-gv", "window-status-format"], capture_output=True, text=True, check=True).stdout.strip()
                self.assertEqual(pt, "on")
                self.assertEqual(sr, user_right)
                self.assertIn("@ai_window_status", wf)

                # Run install.sh twice, then uninstall.sh twice (idempotent, exact cleanup)
                cli_shim = Path(td) / ".local" / "bin" / "tmux-ai-status"
                env_with_bin = dict(env, PATH=f"{cli_shim.parent}:{env.get('PATH', '')}")
                for _ in range(2):
                    inst_res = subprocess.run(
                        [str(REPO_ROOT / "scripts" / "install.sh"), "--socket", sock, "--indicators"],
                        env=env_with_bin,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=10,
                    )
                    self.assertIn("Managed tmux hooks: 8", inst_res.stdout)
                    self.assertIn("Run `tmux-ai-status test` inside tmux", inst_res.stdout)
                self.assertTrue(cli_shim.is_file())
                shim_res = subprocess.run(
                    [str(cli_shim), "doctor", "--socket", sock],
                    env=env_with_bin,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                self.assertIn(f"CLI: {cli_shim}", shim_res.stdout)
                self.assertIn("Managed tmux hooks: 8", shim_res.stdout)
                for _ in range(2):
                    subprocess.run(
                        [str(REPO_ROOT / "scripts" / "uninstall.sh"), "--socket", sock, "--clear-state"],
                        env=env_with_bin,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=10,
                    )
                self.assertFalse(cli_shim.exists())

                # Non-managed CLI binary at ~/.local/bin/tmux-ai-status must never be overwritten or deleted
                cli_shim.parent.mkdir(parents=True, exist_ok=True)
                cli_shim.write_text("#!/usr/bin/env bash\necho custom\n", encoding="utf-8")
                cli_shim.chmod(0o755)
                subprocess.run(
                    [str(REPO_ROOT / "scripts" / "install.sh"), "--socket", sock],
                    env=env_with_bin,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                self.assertIn("echo custom", cli_shim.read_text(encoding="utf-8"))
                subprocess.run(
                    [str(REPO_ROOT / "scripts" / "uninstall.sh"), "--socket", sock],
                    env=env_with_bin,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                self.assertTrue(cli_shim.exists())

                hooks_g_after = subprocess.run(["tmux", "-S", sock, "show-hooks", "-g"], capture_output=True, text=True, check=True).stdout
                hooks_gw_after = subprocess.run(["tmux", "-S", sock, "show-hooks", "-gw"], capture_output=True, text=True, check=True).stdout
                sr_after = subprocess.run(["tmux", "-S", sock, "show-options", "-gv", "status-right"], capture_output=True, text=True, check=True).stdout.strip()
                wf_after = subprocess.run(["tmux", "-S", sock, "show-options", "-gv", "window-status-format"], capture_output=True, text=True, check=True).stdout.strip()
                self.assertIn("client-attached[0]", hooks_g_after)
                self.assertNotIn("[98]", hooks_g_after)
                self.assertNotIn("[98]", hooks_gw_after)
                self.assertEqual(sr_after, user_right)
                self.assertNotIn("@ai_window_status", wf_after)
            finally:
                subprocess.run(["tmux", "-S", sock, "kill-server"], capture_output=True)

    def test_provider_all_skips_missing_clis_and_doctor_fallback_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clean_env = {
                "PATH": "/usr/bin:/bin",
                "HOME": td,
                "PYTHONPATH": str(REPO_ROOT / "src"),
            }
            res = subprocess.run(
                [sys.executable, "-m", "tmux_ai_status.cli", "install", "--provider", "all", "--no-hooks", "--dry-run"],
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertIn("agy CLI not found on PATH", res.stdout)
            self.assertIn("codex CLI not found on PATH", res.stdout)
            self.assertIn("claude CLI not found on PATH", res.stdout)

            doc = subprocess.run(
                [sys.executable, "-m", "tmux_ai_status.cli", "doctor"],
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertIn("CLI: not found on PATH", doc.stdout)
            self.assertIn("python3 -m tmux_ai_status.cli test", doc.stdout)


if __name__ == "__main__":
    unittest.main()
