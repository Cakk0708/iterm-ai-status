#!/usr/bin/env python3
"""Run from a standalone Claude Code bundle or the source checkout."""
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
for src in (root / "lib", root / "../../../src"):
    if (src / "tmux_ai_status").is_dir():
        sys.path.insert(0, str(src))
        break

from tmux_ai_status.cli import main

if __name__ == "__main__":
    sys.exit(main(["hook", "--provider", "claude"] if sys.argv[1:] == ["--hook"] else sys.argv[1:]))
