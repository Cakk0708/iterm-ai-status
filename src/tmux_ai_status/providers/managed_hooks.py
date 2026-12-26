"""Merge command hooks into JSON settings while preserving unrelated handlers and options."""
from __future__ import annotations

import datetime
import json
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple


def _is_managed_handler(handler: Any, markers: Tuple[str, ...]) -> bool:
    if not isinstance(handler, dict):
        return False
    cmd = str(handler.get("command") or "")
    try:
        args = shlex.split(cmd)
    except ValueError:
        return False
    if len(args) == 3 and args[-1] == "--hook" and Path(args[0]).name.startswith("python"):
        return any(args[1].endswith("/" + marker) or args[1] == marker for marker in markers)
    return any(" " in marker and cmd.endswith(marker) for marker in markers)


def _strip_managed_entries_from_event_list(entries: List[Any], markers: Tuple[str, ...]) -> Tuple[List[Any], int]:
    """Remove only tmux-ai-status managed hook handlers from an event's matcher group list."""
    kept_groups: List[Any] = []
    removed = 0
    for group in entries:
        if not isinstance(group, dict):
            kept_groups.append(group)
            continue
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            kept_groups.append(group)
            continue
        remaining = []
        for h in handlers:
            if _is_managed_handler(h, markers):
                removed += 1
            else:
                remaining.append(h)
        if remaining:
            new_group = dict(group)
            new_group["hooks"] = remaining
            kept_groups.append(new_group)
        elif not handlers:
            kept_groups.append(group)
    return kept_groups, removed


def _atomic_write_json(path: Path, data: Mapping[str, Any], *, backup_existing: bool = True) -> Optional[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Optional[Path] = None
    mode = 0o600
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
        if backup_existing:
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            backup = path.with_name(f"{path.name}.bak-{stamp}")
            shutil.copy2(path, backup)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return backup


def hooks_status(path: Path, markers: Tuple[str, ...]) -> Dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "exists": False, "installed_events": [], "installed": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"path": str(path), "exists": True, "installed_events": [], "installed": False, "parse_error": True}
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return {"path": str(path), "exists": True, "installed_events": [], "installed": False}

    installed_events: List[str] = []
    for event_name, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            handlers = group.get("hooks")
            if isinstance(handlers, list) and any(_is_managed_handler(h, markers) for h in handlers):
                installed_events.append(str(event_name))
                break
    return {
        "path": str(path),
        "exists": True,
        "installed_events": installed_events,
        "installed": len(installed_events) > 0,
    }


def install_hooks(
    path: Path, markers: Tuple[str, ...], command: str, events: Tuple[str, ...],
    matchers: Mapping[str, str], timeouts: Mapping[str, int], timeout: int = 5,
) -> Tuple[Path, List[str], Optional[Path]]:
    original = path.read_text(encoding="utf-8") if path.exists() else None
    if original is not None:
        raw = json.loads(original)
        if not isinstance(raw, dict):
            raise ValueError(f"unexpected non-object JSON in {path}")
        data: Dict[str, Any] = raw
    else:
        data = {}

    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
        data["hooks"] = hooks
    elif not isinstance(hooks, dict):
        raise ValueError(f"unexpected non-object 'hooks' field in {path}")

    # First strip any previous managed entries across all events so upgrades are clean.
    for ev_key in list(hooks.keys()):
        if isinstance(hooks[ev_key], list):
            cleaned, removed = _strip_managed_entries_from_event_list(hooks[ev_key], markers)
            if not removed:
                continue
            if cleaned:
                hooks[ev_key] = cleaned
            else:
                del hooks[ev_key]

    registered: List[str] = []
    for event_name in events:
        existing = hooks.get(event_name)
        if existing is None:
            existing = []
        elif not isinstance(existing, list):
            raise ValueError(f"unexpected non-list hooks.{event_name} in {path}")
        max_timeout = timeouts.get(event_name, timeout)
        handler_obj = {
            "type": "command",
            "command": command,
            "timeout": min(timeout, max_timeout),
        }
        group_entry: Dict[str, Any] = {"hooks": [handler_obj]}
        if event_name in matchers:
            group_entry["matcher"] = matchers[event_name]
        existing.append(group_entry)
        hooks[event_name] = existing
        registered.append(event_name)

    if original is not None and json.loads(original) == data:
        return path, registered, None
    backup = _atomic_write_json(path, data, backup_existing=True)
    return path, registered, backup


def uninstall_hooks(
    path: Path, markers: Tuple[str, ...], bundle_dir: Optional[Path],
) -> Tuple[Path, int, Optional[Path]]:
    removed_total = 0
    backup: Optional[Path] = None

    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("hooks"), dict):
            hooks = raw["hooks"]
            for ev_key in list(hooks.keys()):
                if isinstance(hooks[ev_key], list):
                    cleaned, removed = _strip_managed_entries_from_event_list(hooks[ev_key], markers)
                    if not removed:
                        continue
                    removed_total += removed
                    if cleaned:
                        hooks[ev_key] = cleaned
                    else:
                        del hooks[ev_key]
            if removed_total > 0:
                backup = _atomic_write_json(path, raw, backup_existing=True)

    if bundle_dir and (bundle_dir / "lib" / "tmux_ai_status").is_dir():
        shutil.rmtree(bundle_dir)
    return path, removed_total, backup
