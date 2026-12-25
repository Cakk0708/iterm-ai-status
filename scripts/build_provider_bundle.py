#!/usr/bin/env python3
"""Build a self-contained AGY native plugin bundle with zero absolute path dependencies."""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path


def build_antigravity_bundle(repo_root: Path, output_dir: Path) -> Path:
    provider_src = repo_root / "providers" / "antigravity"
    pkg_src = repo_root / "src" / "tmux_ai_status"
    if not provider_src.is_dir() or not pkg_src.is_dir():
        raise FileNotFoundError("expected providers/antigravity and src/tmux_ai_status in repo root")

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    ignore = shutil.ignore_patterns("__pycache__", "*.py[cod]", ".DS_Store")
    shutil.copytree(provider_src, output_dir, dirs_exist_ok=True, ignore=ignore)
    shutil.copytree(pkg_src, output_dir / "lib" / "tmux_ai_status", ignore=ignore)

    entrypoint = output_dir / "scripts" / "entrypoint.py"
    if entrypoint.exists():
        entrypoint.chmod(0o755)
    return output_dir


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=repo_root / "dist" / "tmux-ai-status-antigravity",
        help="Destination directory for the standalone AGY plugin bundle.",
    )
    args = parser.parse_args()
    out = build_antigravity_bundle(repo_root, args.output)
    print(f"Built AGY provider bundle at: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
