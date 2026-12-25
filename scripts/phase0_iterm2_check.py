#!/usr/bin/env python3
"""Reproducible Phase 0 real iTerm2 3.7.10 + tmux 3.6a verification script.

Safeguards:
- Must be run inside an attached local tmux session running under iTerm2.
- Only writes test OSC 7501 sequences to the current tmux session and its own client TTY.
- Never modifies global tmux options or ~/.tmux.conf.
- Never writes to other tmux sessions or iTerm2 tabs; only inspects their session.status
  via AppleScript (read-only) to confirm zero cross-tab contamination.
- Always clears all test OSC 7501 IDs and kills the temporary hidden window in finally.
"""
import base64
import json
import os
import subprocess
import sys
import time


def iterm_statuses():
    script = """
tell application "iTerm2"
  set res to {}
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        tell s
          set vStatus to "none"
          try
            set vStatus to (variable named "session.status") as text
          end try
          set vWait to "none"
          try
            set vWait to (variable named "iterm2.waitingSessionCount") as text
          end try
          set vTty to (variable named "session.tty") as text
        end tell
        set end of res to (vTty & "|" & vStatus & "|" & vWait)
      end repeat
    end repeat
  end repeat
  return res
end tell
"""
    out = subprocess.run(
        ["osascript", "-e", script], capture_output=True, text=True, check=True, timeout=5
    ).stdout.strip()
    parsed = {}
    for item in out.split(", "):
        parts = item.split("|")
        if len(parts) == 3:
            parsed[parts[0]] = {"status": parts[1], "waitingCount": parts[2]}
    return parsed


def write_tty(tty_path: str, data: bytes, timeout: float = 0.5) -> None:
    fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        view = memoryview(data)
        sent = 0
        deadline = time.monotonic() + timeout
        while sent < len(data):
            try:
                written = os.write(fd, view[sent:])
                if written <= 0:
                    raise RuntimeError("zero-byte write")
                sent += written
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"TTY write timed out after {sent}/{len(data)} bytes")
                time.sleep(0.02)
    finally:
        os.close(fd)


def raw_osc(payload: str) -> bytes:
    return b"\x1b]7501;" + payload.encode("ascii") + b"\x07"


def dcs_osc(payload: str) -> bytes:
    return b"\x1bPtmux;\x1b\x1b]7501;" + payload.encode("ascii") + b"\x07\x1b\\"


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def main() -> int:
    tmux_env = os.environ.get("TMUX", "")
    cur_pane = os.environ.get("TMUX_PANE", "")
    if not tmux_env or not cur_pane:
        print("Error: run this script inside an attached tmux pane under iTerm2.", file=sys.stderr)
        return 1
    socket = tmux_env.rsplit(",", 2)[0]

    def tmux(*args: str) -> str:
        return subprocess.run(
            ["tmux", "-S", socket, *args], capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()

    session_id = tmux("display-message", "-p", "-t", cur_pane, "#{session_id}")
    clients = tmux("list-clients", "-t", session_id, "-F", "#{client_tty}\t#{client_control_mode}").splitlines()
    if len(clients) != 1:
        print(f"Error: expected exactly 1 attached client for {session_id}, got {clients}", file=sys.stderr)
        return 1
    client_tty, cmode = clients[0].split("\t")
    if cmode != "0":
        print("Error: control mode (-CC) client is not supported for this check.", file=sys.stderr)
        return 1

    baseline = iterm_statuses()
    if client_tty not in baseline:
        print(f"Error: client TTY {client_tty} not found in iTerm2 sessions.", file=sys.stderr)
        return 1
    other_ttys = [tty for tty in baseline if tty != client_tty]

    results = {
        "session_id": session_id,
        "client_tty": client_tty,
        "baseline_current": baseline[client_tty],
        "baseline_others": {tty: baseline[tty]["status"] for tty in other_ttys},
    }

    tmp_pane = None
    ns = "tmux-ai-status/p0check"
    try:
        tmp_info = tmux(
            "new-window", "-d", "-P", "-t", session_id, "-n", "p0-hidden",
            "-F", "#{pane_id}\t#{pane_tty}\t#{window_active}",
            "sleep 30",
        )
        tmp_pane, tmp_tty, tmp_active = tmp_info.split("\t")
        assert tmp_active == "0", "temporary window must be hidden"

        # 1. Pain Point A under allow-passthrough on
        write_tty(tmp_tty, dcs_osc(f"id={ns}/hid-on:state=blocked:title={b64('Hidden On')}:app=agy"))
        time.sleep(0.35)
        st1 = iterm_statuses()
        results["hidden_dcs_passthrough_on"] = {
            "status": st1[client_tty]["status"],
            "reached": st1[client_tty]["status"] in ("waiting", "blocked"),
        }

        # 2. Route B: direct raw OSC to client TTY
        time.sleep(1.0)
        write_tty(client_tty, raw_osc(f"id={ns}/route-b:state=blocked:title={b64('Route B')}:app=agy"))
        time.sleep(0.4)
        st2 = iterm_statuses()
        write_tty(client_tty, raw_osc(f"id={ns}/route-b:state=clear"))
        time.sleep(1.0)
        st2_clr = iterm_statuses()
        results["hidden_route_b_direct_client_tty"] = {
            "reached": st2[client_tty]["status"] in ("waiting", "blocked"),
            "cleared_reverted": st2_clr[client_tty]["status"] == baseline[client_tty]["status"],
            "others_unchanged": all(st2[t]["status"] == baseline[t]["status"] for t in other_ttys),
        }

        # 3. Route A (per-pane allow-passthrough all)
        tmux("set-option", "-p", "-t", tmp_pane, "allow-passthrough", "all")
        write_tty(tmp_tty, dcs_osc(f"id={ns}/hid-all:state=blocked:title={b64('Hidden All')}:app=agy"))
        time.sleep(0.4)
        st3 = iterm_statuses()
        write_tty(client_tty, raw_osc(f"id={ns}/hid-all:state=clear"))
        time.sleep(1.0)
        results["hidden_dcs_pane_passthrough_all"] = {
            "reached": st3[client_tty]["status"] in ("waiting", "blocked"),
            "others_unchanged": all(st3[t]["status"] == baseline[t]["status"] for t in other_ttys),
        }

        # 4. Multi-ID coexistence (done preserved against another task's working)
        write_tty(client_tty, raw_osc(f"id={ns}/t1:state=working:title={b64('Win1')}:app=agy"))
        write_tty(client_tty, raw_osc(f"id={ns}/t2:state=working:title={b64('Win2')}:app=agy"))
        time.sleep(0.35)
        write_tty(client_tty, raw_osc(f"id={ns}/t1:state=done:title={b64('Win1')}:app=agy"))
        time.sleep(0.4)
        st4_after_done = iterm_statuses()
        write_tty(client_tty, raw_osc(f"id={ns}/t2:state=working:title={b64('Win2')}:app=agy"))
        time.sleep(0.4)
        st4_done = iterm_statuses()
        write_tty(client_tty, raw_osc(f"id={ns}/t1:state=clear"))
        time.sleep(0.4)
        st4_after_clear = iterm_statuses()
        results["multi_id_coexistence"] = {
            "after_t1_done": st4_after_done[client_tty]["status"],
            "after_t2_working": st4_done[client_tty]["status"],
            "done_preserved_against_working": (
                st4_after_done[client_tty]["status"] == "done"
                and st4_done[client_tty]["status"] == "done"
            ),
            "reverted_to_working_after_clear_t1": st4_after_clear[client_tty]["status"] == "working",
            "others_unchanged": all(st4_done[t]["status"] == baseline[t]["status"] for t in other_ttys),
        }

        # 5. Namespace prefix clear
        time.sleep(1.0)
        write_tty(client_tty, raw_osc(f"id={ns}/sub/child:state=blocked:app=agy"))
        time.sleep(0.4)
        st5_before = iterm_statuses()
        write_tty(client_tty, raw_osc(f"id={ns}:state=clear"))
        time.sleep(0.4)
        st5_after = iterm_statuses()
        results["prefix_clear"] = {
            "before": st5_before[client_tty]["status"],
            "after": st5_after[client_tty]["status"],
            "cleared": st5_before[client_tty]["status"] in ("waiting", "blocked")
            and st5_after[client_tty]["status"] == baseline[client_tty]["status"],
        }
    finally:
        try:
            write_tty(client_tty, raw_osc(f"id={ns}:state=clear"))
        except Exception:
            pass
        if tmp_pane:
            subprocess.run(["tmux", "-S", socket, "kill-pane", "-t", tmp_pane], capture_output=True)

    time.sleep(0.3)
    final_st = iterm_statuses()
    results["final_others_unchanged"] = all(
        final_st[t]["status"] == baseline[t]["status"] for t in other_ttys
    )
    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
