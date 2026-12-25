#!/usr/bin/env python3
"""Self-contained AGY native plugin entrypoint for tmux-ai-status-antigravity.

Module search order (strictly relative, never hardcoded to a developer path):
1. Bundled ``./lib`` inside a built provider plugin package.
2. Repository ``../../src`` when invoked directly from the source tree.
3. Standard Python environment (if ``tmux-ai-status`` was pip-installed).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (_PLUGIN_ROOT / "lib", _PLUGIN_ROOT.parents[1] / "src"):
    if (_candidate / "tmux_ai_status").is_dir():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from tmux_ai_status.cli import main as cli_main  # noqa: E402
from tmux_ai_status.core.service import handle_hook_fail_open  # noqa: E402
from tmux_ai_status.providers.antigravity import set_legacy_enabled  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--hook", action="store_true")
    group.add_argument("--doctor", action="store_true")
    group.add_argument("--test", action="store_true")
    group.add_argument("--disable-legacy", action="store_true")
    group.add_argument("--enable-legacy", action="store_true")
    args = parser.parse_args()

    if args.hook:
        try:
            payload = json.load(sys.stdin)
        except Exception:
            payload = None
        response = handle_hook_fail_open("antigravity", payload)
        print(json.dumps(response))
        return 0
    if args.doctor:
        return cli_main(["doctor"])
    if args.test:
        return cli_main(["test"])
    print(set_legacy_enabled(args.enable_legacy))
    return 0


if __name__ == "__main__":
    sys.exit(main())
