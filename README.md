# AGY iTerm2 Status

Automatically display Antigravity CLI agent lifecycle states in iTerm2 tabs while
using regular tmux sessions. No global AGY hooks file needs to be created on a
new machine. The plugin uses native AGY hooks and the OSC 7501 Program Status
Protocol, wrapping reports in tmux DCS passthrough.

## Prerequisites

- macOS with iTerm2 supporting Session Status (verified environment: 3.7.10).
- tmux with passthrough support (verified environment: 3.6a).
- Antigravity CLI supporting native lifecycle hooks (verified environment: 1.6.4).
- Python 3.8+ on the shell PATH. No third-party Python packages required.
- In ~/.tmux.conf, enable `set -g allow-passthrough on` and reload with
  `tmux source-file ~/.tmux.conf`. Do not enable passthrough on untrusted sessions.

## Install (new machine)

From the directory containing this README:

```bash
agy plugin validate --strict .
agy plugin install .
```

Launch a new AGY session inside tmux. For isolated testing, run
`AGY_CLI_OSC7501=off agy` so only plugin status reporting is in use.
In AGY, enter `/hooks` and check SessionStart, PreInvocation, and Stop.

On a hosted GitHub repository with this plugin at its root, AGY also supports:

```bash
agy plugin install https://github.com/YOUR_GITHUB_USERNAME/agy-iterm-status
```

The URL above is an example, not a published repository.

## Existing installation migration

If you installed the earlier standalone global hook named iterm2-tmux-status,
install this plugin first, then run from this repository:

```bash
python3 scripts/status.py --disable-legacy
```

The script checks that the old group contains only the known adapter, backs up
the JSON file, and marks only that group disabled. It does not delete the
adapter or alter other hooks. While the legacy group is enabled, the plugin
skips events to avoid emitting the same state twice. Restart AGY after your
active tasks finish. For rollback, disable the new plugin and run
`python3 scripts/status.py --enable-legacy`, then restart AGY.

## Verify

Inside a visible tmux Pane:

```bash
python3 scripts/status.py --doctor
python3 scripts/status.py --test
```

The test sends working, sleeps five seconds, and sends done. Submit a real task
through AGY afterwards and inspect:

```bash
tail -n 30 ~/.gemini/config/agy-iterm-status-plugin.log
```

Log lines beginning with the current datetime contain only state/event, target
Pane, and outcome metadata—no prompts, transcripts, or tool result contents.
In iTerm2, use View > Toolbelt > Session Status, enable Show Status on Tabs,
and enable notifications for done and error patterns. macOS notification
permission must be granted by the user. The bell/native notifications can be
left enabled for approvals and questions; turn off redundant completion alerts
if desired.

## State behavior

| AGY event | Result |
|---|---|
| SessionStart | idle |
| PreInvocation | working |
| Stop with fullyIdle true and normal termination | done (turn ended, check result) |
| Stop with live asynchronous work | working |
| Stop with error or invocation/token limit | error |
| User canceled, fully idle | idle |
| Subagent event | ignored |
| Outside tmux | ignored |

The plugin targets the exact pane using TMUX and TMUX_PANE, never the currently
focused pane as fallback. Status sending is best effort; a detached/invisible
pane cannot necessarily deliver DCS passthrough to iTerm2. Permission waiting is
not inferred from tool hooks, as AGY does not expose a reliable specific waiting
event in this native hook set. Existing AGY desktop notifications continue to
cover user-action requests. A background operation finishing after Stop may
need another lifecycle event to refresh the status. AGY plugin support and
iTerm2 status rendering on other operating systems are not guaranteed.

## Development

```bash
python3 -m unittest discover -s tests -v
agy plugin validate --strict .
```

No iTerm2 preferences, tmux configuration, AGY credentials or project paths are
bundled. The plugin does not install tmux, modify the user's entire dotfiles, or
change notification permissions.
# iterm-ai-status
