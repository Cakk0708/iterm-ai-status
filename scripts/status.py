#!/usr/bin/env python3
"""AGY native plugin: report agent lifecycle status to iTerm2 via tmux."""
import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LEGACY_GROUP = "iterm2-tmux-status"
EVENTS = ("SessionStart", "PreInvocation", "Stop")
CONFIG_DIR = Path.home() / ".gemini" / "config"
LEGACY_FILE = CONFIG_DIR / "hooks.json"
LEGACY_SCRIPT = CONFIG_DIR / "agy-iterm-status.py"
LOG = CONFIG_DIR / "agy-iterm-status-plugin.log"


def legacy_group(data):
    group = data.get(LEGACY_GROUP) if isinstance(data, dict) else None
    if not isinstance(group, dict):
        return None
    # Only recognize the exact earlier adapter; never disable an unrelated group.
    for event in EVENTS:
        handlers = group.get(event)
        if not isinstance(handlers, list) or not handlers:
            return None
        for handler in handlers:
            if not isinstance(handler, dict):
                return None
            try:
                args = shlex.split(handler.get("command", ""))
            except (TypeError, ValueError):
                return None
            if str(LEGACY_SCRIPT) not in args or "--hook" not in args:
                return None
    return group


def legacy_enabled():
    try:
        group = legacy_group(json.loads(LEGACY_FILE.read_text(encoding="utf-8")))
        return group is not None and group.get("enabled", True) is not False
    except (OSError, ValueError):
        return False


def set_legacy_enabled(enabled):
    if not LEGACY_FILE.exists():
        print("没有旧版全局 Hook，无需迁移。")
        return
    data = json.loads(LEGACY_FILE.read_text(encoding="utf-8"))
    group = legacy_group(data)
    if group is None:
        if isinstance(data, dict) and LEGACY_GROUP in data:
            raise ValueError("存在无法确认来源的同名 Hook，未修改。")
        print("没有旧版全局 Hook，无需迁移。")
        return
    if (group.get("enabled", True) is not False) == enabled:
        print("旧版 Hook 已处于目标状态。")
        return
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = LEGACY_FILE.with_name("hooks.json.bak-" + stamp)
    shutil.copy2(LEGACY_FILE, backup)
    group["enabled"] = enabled
    fd, tmp = tempfile.mkstemp(dir=LEGACY_FILE.parent, prefix=".hooks.json.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, stat.S_IMODE(LEGACY_FILE.stat().st_mode))
        os.replace(tmp, LEGACY_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print("旧版 Hook 已" + ("启用" if enabled else "停用") + "；备份：" + str(backup))
    print("请在任务结束后重新启动 AGY，避免当前已加载的旧 Hook 继续执行。")


def status_for_event(payload):
    # A subagent's Stop must not replace the root agent's state.
    root = payload.get("rootConversationId")
    convo = payload.get("conversationId")
    if root and convo and root != convo:
        return None
    event = payload.get("hookEventName")
    if event == "SessionStart":
        return "idle"
    if event == "PreInvocation":
        return "working"
    if event != "Stop":
        return None
    reason = str(payload.get("terminationReason", ""))
    if reason == "ERROR" or payload.get("error") or reason.startswith("MAX_"):
        return "error"
    if payload.get("fullyIdle") is False:
        # Some async tasks still run. Avoid a false completed notification.
        return "working"
    if reason == "USER_CANCELED":
        return "idle"
    if reason in {"NO_TOOL_CALL", "TERMINAL_STEP_TYPE", "TERMINAL_CUSTOM_HOOK", "INJECTED_RESPONSE"} and payload.get("fullyIdle") is True:
        # Done means the turn ended and is ready for review, not verified task success.
        return "done"
    # An unknown stop reason is not reliable evidence that the turn has ended.
    return "idle"


def osc_packet(state):
    if state not in {"idle", "working", "blocked", "done", "error", "clear"}:
        raise ValueError("invalid state")
    return b"\x1bPtmux;\x1b\x1b]7501;state=" + state.encode("ascii") + b":app=agy\x07\x1b\\"
    

def emit(state):
    # Never target the active tmux pane implicitly: multiple projects may be open.
    pane = os.environ.get("TMUX_PANE", "")
    tmux_env = os.environ.get("TMUX", "")
    if not re.fullmatch(r"%[0-9]+", pane) or not tmux_env:
        raise RuntimeError("未取得 TMUX/TMUX_PANE，跳过状态发送")
    socket = tmux_env.rsplit(",", 2)[0]
    if not socket.startswith("/"):
        raise RuntimeError("tmux socket 路径无效")
    tmux = shutil.which("tmux")
    if not tmux:
        raise RuntimeError("找不到 tmux")
    result = subprocess.run(
        [tmux, "-S", socket, "display-message", "-p", "-t", pane,
         "#{pane_id}\t#{pane_tty}"],
        check=True, capture_output=True, text=True, timeout=2,
    )
    fields = result.stdout.rstrip("\r\n").split("\t")
    if len(fields) != 2 or fields[0] != pane:
        raise RuntimeError("tmux Pane 定位失败")
    tty = fields[1]
    if not re.fullmatch(r"/dev/(ttys[0-9A-Za-z]+|pts/[0-9]+)", tty):
        raise RuntimeError("未识别的 Pane TTY")
    info = os.stat(tty)
    if not stat.S_ISCHR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("目标不是当前用户的终端设备")
    packet = osc_packet(state)
    fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        n = os.write(fd, packet)
        if n != len(packet):
            raise RuntimeError("状态指令发送不完整")
    finally:
        os.close(fd)
    return pane


def log(event, state, result):
    # Only diagnostic metadata; no prompts, conversation texts, or tool output.
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 128 * 1024:
            os.replace(LOG, LOG.with_suffix(".log.old"))
        message = f"{datetime.datetime.now().isoformat(timespec='seconds')} {event} {state} {result}\n"
        fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            out.write(message)
    except OSError:
        pass


def hook():
    event = ""
    state = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("invalid hook payload")
        event = str(payload.get("hookEventName", ""))
        state = status_for_event(payload)
        if state and os.environ.get("TMUX_PANE") and os.environ.get("TMUX") and not legacy_enabled():
            pane = emit(state)
            detail = "plugin sent " + pane
            if event == "Stop":
                reason = str(payload.get("terminationReason", ""))
                if re.fullmatch(r"[A-Z_]{1,64}", reason):
                    detail += " reason=" + reason
                detail += " fullyIdle=" + str(payload.get("fullyIdle") is True)
            log(event, state, detail)
    except Exception as exc:
        # No traceback or arbitrary text on stdout: AGY expects JSON only.
        # Do not reveal hook input; error type is sufficient for diagnostics.
        log(event or "unknown", state or "-", "error " + type(exc).__name__ + (
            " (not in tmux)" if not os.environ.get("TMUX_PANE") else ""
        ))
    print(json.dumps({"decision": "stop"} if event == "Stop" else {}))


def test():
    print("测试中：working，5 秒后 done。", flush=True)
    pane = emit("working")
    time.sleep(5)
    emit("done")
    print("已向 Pane " + pane + " 发送两次状态。")



def doctor():
    print("Python:", sys.version.split()[0])
    tmux = shutil.which("tmux")
    print("tmux:", tmux or "not found")
    print("Inside tmux:", bool(os.environ.get("TMUX") and os.environ.get("TMUX_PANE")))
    print("Legacy global hook:", "enabled; plugin will skip duplicate events" if legacy_enabled() else "absent or disabled")
    print("Log:", LOG)
    if tmux and os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
        try:
            value = subprocess.run(
                [tmux, "show-options", "-pAv", "-t", os.environ["TMUX_PANE"], "allow-passthrough"],
                capture_output=True, text=True, timeout=2, check=True,
            ).stdout.strip()
            print("allow-passthrough:", value or "unknown")
        except (OSError, subprocess.SubprocessError):
            print("allow-passthrough: unavailable (check manually)")
    print("Run --test inside a visible tmux pane to confirm iTerm2 receives the status.")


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
