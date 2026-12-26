#!/usr/bin/env python3
"""Self-contained Codex CLI hook entrypoint for tmux-ai-status.

Module search order (strictly relative, never hardcoded to a developer path):
1. Bundled ``./lib`` alongside this entrypoint (e.g. ``~/.codex/hooks/tmux-ai-status/lib``).
2. Repository ``../../src`` or ``../../../src`` when invoked directly from the source tree.
3. Standard Python environment (if ``tmux-ai-status`` was pip-installed).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
for _candidate in (
    _SCRIPT_DIR / "lib",
    _SCRIPT_DIR.parent / "lib",
    _SCRIPT_DIR.parents[2] / "src" if len(_SCRIPT_DIR.parents) >= 3 else _SCRIPT_DIR,
):
    if (_candidate / "tmux_ai_status").is_dir():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from tmux_ai_status.cli import main as cli_main  # noqa: E402
from tmux_ai_status.core.service import handle_hook_fail_open  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--hook", action="store_true")
    group.add_argument("--doctor", action="store_true")
    group.add_argument("--test", action="store_true")
    args = parser.parse_args()

    if args.hook:
        try:
            payload = json.load(sys.stdin)
        except Exception:
            payload = None
        response = handle_hook_fail_open("codex", payload)
        print(json.dumps(response))
        return 0
    if args.doctor:
        return cli_main(["doctor"])
    return cli_main(["test", "--provider", "codex"])


if __name__ == "__main__":
    sys.exit(main())
