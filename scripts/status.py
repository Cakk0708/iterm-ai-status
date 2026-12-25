#!/usr/bin/env python3
"""AGY native plugin entrypoint backed by the unified tmux-ai-status core."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

# Resolve bundled src/ relative to this script; never depend on hardcoded local paths.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from tmux_ai_status.cli import main as cli_main  # noqa: E402
from tmux_ai_status.core.service import (  # noqa: E402
    DEFAULT_CONFIG_DIR,
    DEFAULT_LOG_PATH,
    SafeLogger,
    StatusService,
)
from tmux_ai_status.models import StatusEvent  # noqa: E402
from tmux_ai_status.providers.antigravity import (  # noqa: E402
    AntigravityProvider,
    EVENTS,
    LEGACY_FILE,
    LEGACY_GROUP,
    LEGACY_SCRIPT,
    legacy_enabled as _legacy_enabled,
    legacy_group as _legacy_group,
    set_legacy_enabled as _set_legacy_enabled,
)
from tmux_ai_status.terminals.osc7501 import (  # noqa: E402
    encode_dcs_osc7501,
    osc_state_for_internal,
)
from tmux_ai_status.tmux.client import TmuxClient  # noqa: E402

CONFIG_DIR = DEFAULT_CONFIG_DIR
LOG = DEFAULT_LOG_PATH

_PROVIDER = AntigravityProvider()
_ACTIVE_HOOK_EVENT: Optional[StatusEvent] = None
_LAST_REPORT_SUMMARY: Optional[str] = None


def legacy_group(data):
    return _legacy_group(data, legacy_script=LEGACY_SCRIPT)


def legacy_enabled():
    return _legacy_enabled(legacy_file=LEGACY_FILE, legacy_script=LEGACY_SCRIPT)


def set_legacy_enabled(enabled):
    message = _set_legacy_enabled(
        enabled,
        legacy_file=LEGACY_FILE,
        legacy_script=LEGACY_SCRIPT,
    )
    print(message)


def status_for_event(payload):
    event = _PROVIDER.parse_hook(payload)
    if event is None:
        return None
    return osc_state_for_internal(event.state)


def osc_packet(state, task_id=None, title=None):
    return encode_dcs_osc7501(state, task_id=task_id, app="agy", title=title)


def log(event, state, result):
    SafeLogger(LOG).write(event, state, result)


def emit(state):
    """Store state on the source tmux pane and route to outer terminal clients."""
    global _LAST_REPORT_SUMMARY
    tmux, pane_id = TmuxClient.from_env()
    event = _ACTIVE_HOOK_EVENT or StatusEvent(
        provider="antigravity",
        app="agy",
        state=state,
        event_name="DirectEmit",
    )
    service = StatusService(tmux, logger=SafeLogger(LOG))
    _, report = service.process_event(pane_id, event)
    _LAST_REPORT_SUMMARY = report.summary()
    return pane_id


def hook():
    global _ACTIVE_HOOK_EVENT, _LAST_REPORT_SUMMARY
    event_name = ""
    state = None
    response = {}
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("invalid hook payload")
        event_name = str(payload.get("hookEventName", ""))
        response = _PROVIDER.hook_response(payload)
        parsed = _PROVIDER.parse_hook(payload)
        state = osc_state_for_internal(parsed.state) if parsed is not None else None
        if parsed is not None and os.environ.get("TMUX_PANE") and os.environ.get("TMUX") and not legacy_enabled():
            _ACTIVE_HOOK_EVENT = parsed
            _LAST_REPORT_SUMMARY = None
            try:
                pane = emit(state)
            finally:
                _ACTIVE_HOOK_EVENT = None
            # When emit() is mocked in legacy unit tests, _LAST_REPORT_SUMMARY stays None.
            if _LAST_REPORT_SUMMARY is None:
                log(event_name, state, "plugin sent " + str(pane))
    except Exception as exc:
        # No traceback or arbitrary text on stdout: AGY expects JSON only.
        log(
            event_name or "unknown",
            state or "-",
            "error "
            + type(exc).__name__
            + (" (not in tmux)" if not os.environ.get("TMUX_PANE") else ""),
        )
    print(json.dumps(response))


def test():
    print("测试中：working，5 秒后 done。", flush=True)
    pane = emit("working")
    if _LAST_REPORT_SUMMARY:
        print("working:", _LAST_REPORT_SUMMARY, flush=True)
    time.sleep(5)
    emit("done")
    if _LAST_REPORT_SUMMARY:
        print("done:", _LAST_REPORT_SUMMARY, flush=True)
    print("已向 Pane " + pane + " 发送两次状态。")


def doctor():
    cli_main(["doctor"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--hook", action="store_true")
    group.add_argument("--test", action="store_true")
    group.add_argument("--doctor", action="store_true")
    group.add_argument("--disable-legacy", action="store_true")
    group.add_argument("--enable-legacy", action="store_true")
    args = parser.parse_args()
    try:
        if args.hook:
            hook()
        elif args.test:
            test()
        elif args.doctor:
            doctor()
        else:
            set_legacy_enabled(args.enable_legacy)
    except Exception as exc:
        print("失败：" + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
