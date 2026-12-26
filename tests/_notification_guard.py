"""Keep synthetic tmux events away from the user's notification workers."""
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch


def isolate_notifications(case: TestCase, directory: str) -> None:
    # Set these before starting tmux so its out-of-process hooks inherit them.
    root = Path(directory)
    config = root / "notifier.json"
    config.write_text('{"enabled":false,"mode":"silent"}', encoding="utf-8")
    env = patch.dict(os.environ, {
        "TMUX_AI_STATUS_NOTIFIER_CONFIG": str(config),
        "TMUX_AI_STATUS_LOG": str(root / "hooks.log"),
    })
    env.start()
    case.addCleanup(env.stop)

    # Catch regressions before a detached process can play audio or call TTS.
    worker = patch("tmux_ai_status.core.service.spawn_async_notify_worker")
    spawn = worker.start()
    case.addCleanup(worker.stop)
    case.addCleanup(spawn.assert_not_called)
