#!/usr/bin/env python3
"""Build self-contained provider bundles (AGY / Codex / Claude) with zero absolute path dependencies."""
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


def build_command_bundle(repo_root: Path, output_dir: Path, provider: str) -> Path:
    entrypoint_src = repo_root / "providers" / provider / "scripts" / "entrypoint.py"
    pkg_src = repo_root / "src" / "tmux_ai_status"
    if not entrypoint_src.is_file() or not pkg_src.is_dir():
        raise FileNotFoundError(f"expected providers/{provider}/scripts/entrypoint.py and src/tmux_ai_status in repo root")

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    ignore = shutil.ignore_patterns("__pycache__", "*.py[cod]", ".DS_Store")
    dest_entry = output_dir / "entrypoint.py"
    shutil.copy2(entrypoint_src, dest_entry)
    dest_entry.chmod(0o755)
    shutil.copytree(pkg_src, output_dir / "lib" / "tmux_ai_status", ignore=ignore)
    return output_dir


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=("antigravity", "codex", "claude"),
        default="antigravity",
        help="Provider bundle to build (default: antigravity).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination directory for the standalone provider bundle.",
    )
    args = parser.parse_args()
    if args.provider in ("codex", "claude"):
        target = args.output or (repo_root / "dist" / f"tmux-ai-status-{args.provider}")
        out = build_command_bundle(repo_root, target, args.provider)
        print(f"Built {args.provider.title()} provider bundle at: {out}")
    else:
        target = args.output or (repo_root / "dist" / "tmux-ai-status-antigravity")
        out = build_antigravity_bundle(repo_root, target)
        print(f"Built AGY provider bundle at: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
