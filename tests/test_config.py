"""Unit tests for unified zero-dependency YAML + .env configuration."""
from __future__ import annotations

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
from tmux_ai_status.core.config import (
    DEFAULT_CONFIG_YAML_TEMPLATE,
    load_effective_env,
    parse_dotenv,
    parse_yaml_stdlib,
    update_yaml_section_bool,
)
from tmux_ai_status.core.notifier import load_notifier_config, save_notifier_config
from tmux_ai_status.core.summarizer import load_summarizer_config


class UnifiedConfigTests(unittest.TestCase):
    def test_parse_dotenv_handles_export_quotes_and_comments(self) -> None:
        raw = """
        # leading comment
        VOLC_TTS_API_KEY="abc#123" # trailing comment
        export VOLC_TTS_VOICE_ID='zh_female_demo'
        DEEPSEEK_API_KEY=sk-plain-value  # comment
        INVALID-KEY=ignored
        EMPTY=
        """
        parsed = parse_dotenv(raw)
        self.assertEqual(parsed["VOLC_TTS_API_KEY"], "abc#123")
        self.assertEqual(parsed["VOLC_TTS_VOICE_ID"], "zh_female_demo")
        self.assertEqual(parsed["DEEPSEEK_API_KEY"], "sk-plain-value")
        self.assertEqual(parsed["EMPTY"], "")
        self.assertNotIn("INVALID-KEY", parsed)

    def test_stdlib_yaml_parser_handles_template_and_example_file(self) -> None:
        for text in (
            DEFAULT_CONFIG_YAML_TEMPLATE,
            (ROOT / "config.example.yaml").read_text(encoding="utf-8"),
        ):
            data = parse_yaml_stdlib(text)
            self.assertIsInstance(data, dict)
            self.assertIn("notifier", data)
            self.assertIn("summarizer", data)
            noti = data["notifier"]
            self.assertIs(noti["enabled"], True)
            self.assertEqual(noti["mode"], "tone")
            self.assertEqual(noti["foreground_mode"], "tone")
            self.assertIs(noti["respect_system_mute"], True)
            self.assertAlmostEqual(noti["volume"], 0.5)
            self.assertEqual(noti["notify_states"], ["done", "waiting", "error"])
            self.assertEqual(noti["state_modes"], {"done": "tone", "waiting": "tone", "error": "tts"})
            self.assertEqual(noti["tones"], {"done": "rise", "waiting": "double", "error": "fall"})
            self.assertEqual(noti["volc_tts"]["model_id"], "doubao-seed-tts-3.0")
            self.assertIs(noti["volc_tts"]["fallback_to_say"], True)
            summ = data["summarizer"]
            self.assertIs(summ["enabled"], False)
            self.assertEqual(summ["max_chars"], 8)

    def test_unified_yaml_and_dotenv_load_notifier_and_summarizer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_yaml = root / "config.yaml"
            cfg_yaml.write_text(
                """
notifier:
  enabled: true
  mode: tts
  foreground_mode: tone
  respect_system_mute: true
  tts_provider: volc
  state_modes:
    done: tone
    error: tts
  tones:
    done: crisp
  volc_tts:
    speed: 1.15
summarizer:
  enabled: true
  provider: deepseek
  model: deepseek-chat
  max_chars: 6
""",
                encoding="utf-8",
            )
            dotenv = root / ".env"
            dotenv.write_text(
                "VOLC_TTS_API_KEY=dotenv-volc-key\n"
                "VOLC_TTS_VOICE_ID=dotenv-voice\n"
                "DEEPSEEK_API_KEY=dotenv-ds-key\n",
                encoding="utf-8",
            )

            env = {"TMUX_AI_STATUS_CONFIG": str(cfg_yaml)}
            noti = load_notifier_config(env=env)
            self.assertEqual(noti.config_path, cfg_yaml)
            self.assertTrue(noti.enabled)
            self.assertEqual(noti.mode, "tts")
            self.assertEqual(noti.foreground_mode, "tone")
            self.assertEqual(noti.state_modes, {"done": "tone", "error": "tts"})
            self.assertEqual(noti.tones["done"], "crisp")
            self.assertEqual(noti.tts_provider, "volc")
            self.assertTrue(noti.volc_tts.is_ready)
            self.assertEqual(noti.volc_tts.api_key, "dotenv-volc-key")
            self.assertEqual(noti.volc_tts.voice_id, "dotenv-voice")
            self.assertAlmostEqual(noti.volc_tts.speed, 1.15)

            summ = load_summarizer_config(env=env)
            self.assertEqual(summ.config_path, cfg_yaml)
            self.assertTrue(summ.is_ready)
            self.assertEqual(summ.api_key, "dotenv-ds-key")
            self.assertEqual(summ.max_chars, 6)

            # Process env takes precedence over .env
            env_override = {**env, "DEEPSEEK_API_KEY": "process-ds-key"}
            merged, loaded = load_effective_env(env=env_override, config_path=cfg_yaml, include_defaults=False)
            self.assertEqual(merged["DEEPSEEK_API_KEY"], "process-ds-key")
            self.assertEqual(loaded, [dotenv])

            # save_notifier_config refuses to clobber YAML with JSON
            with self.assertRaises(ValueError):
                save_notifier_config(noti)

    def test_update_yaml_bool_preserves_comments_and_cli_config_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_yaml = root / "config.yaml"
            env_file = root / ".env"

            self.assertEqual(
                main(["config", "init", "--path", str(cfg_yaml), "--env-path", str(env_file)]),
                0,
            )
            self.assertTrue(cfg_yaml.is_file())
            self.assertTrue(env_file.is_file())
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

            # In-place toggle of notifier.enabled preserves comments & summarizer.enabled
            self.assertTrue(update_yaml_section_bool(cfg_yaml, "notifier", "enabled", False))
            content = cfg_yaml.read_text(encoding="utf-8")
            self.assertIn("# tmux-ai-status 统一配置文件", content)
            self.assertFalse(load_notifier_config(env={"TMUX_AI_STATUS_CONFIG": str(cfg_yaml)}).enabled)
            self.assertFalse(load_summarizer_config(env={"TMUX_AI_STATUS_CONFIG": str(cfg_yaml)}).enabled)

            # CLI `notifier on` / `off` work directly on unified YAML
            with mock.patch.dict(os.environ, {"TMUX_AI_STATUS_CONFIG": str(cfg_yaml)}, clear=False):
                os.environ.pop("TMUX_AI_STATUS_NOTIFIER_CONFIG", None)
                self.assertEqual(main(["notifier", "on"]), 0)
                self.assertTrue(load_notifier_config().enabled)
                self.assertEqual(main(["notifier", "off"]), 0)
                self.assertFalse(load_notifier_config().enabled)
                self.assertEqual(main(["config", "status"]), 0)


if __name__ == "__main__":
    unittest.main()
