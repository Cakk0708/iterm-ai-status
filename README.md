# tmux-ai-status

Multi-pane, provider-decoupled terminal task status management for **tmux** and **iTerm2** (OSC 7501 Program Status Protocol).

`tmux-ai-status` tracks each tmux pane's AI agent lifecycle independently inside tmux user options (`@ai_status_record`), assigns each pane a unique OSC 7501 task ID, and routes background/hidden-window completions directly to the owning session's local iTerm2 tab—without requiring `allow-passthrough all` and without cross-pane or cross-session status collisions.

> On macOS with regular tmux and iTerm2, run AGY, Codex CLI and Claude Code in separate panes and show per-session counts in tab titles.

---

## Verified Compatibility Matrix

| Component | Verified Version | Support Status |
|---|---|---|
| macOS | macOS (local) | Verified |
| iTerm2 | `3.7.10` (Session Status / OSC 7501) | Verified |
| tmux | `3.6a` (regular tmux mode) | Verified |
| Antigravity CLI (AGY) | `1.6.4` | Verified (Phase 1–3, including `[?]` waiting state on `ask_question`) |
| Codex CLI | `0.180.0` (`~/.codex/hooks.json`) | Supported (`waiting` on `PermissionRequest` / `request_user_input`, `Interrupt`, window summarizer) |
| Python | `3.10.10` (requires `3.8+`, stdlib only) | Verified |
| `tmux -CC` (Control Mode) | — | Explicitly detected & safely skipped |
| Nested tmux / GNU screen | — | Explicitly detected & safely skipped |
| Remote SSH + local iTerm2 | — | Not yet verified |
| Claude Code | `2.1.7` | Isolated installation and simulated hooks tested. Newer failure and interrupt hooks are version-gated |
| Gemini CLI | — | Planned |

---

## How It Works

1. **Provider Adapter** (`src/tmux_ai_status/providers/antigravity.py`) normalizes lifecycle hook JSON into a provider-agnostic `StatusEvent` (ignoring subagents, preserving `fullyIdle=false` as background/working, never logging prompts/transcripts/tool outputs).
2. **State Machine & Pane Store** (`src/tmux_ai_status/core/state_store.py`) persists state per pane in `@ai_status_record` (and derived `@ai_status`) under a per-server file lock, isolated by tmux server instance (`#{pid}-#{start_time}`).
3. **Explicit Client TTY Routing (Route B, default)** (`src/tmux_ai_status/core/router.py`) resolves all sessions containing the pane's window (supporting linked windows), validates attached local iTerm2 client TTYs, and sends native OSC 7501 with an independent task ID (`tmux-ai-status/s<pid>-<start>/pane-<num>`).
   - Works with `allow-passthrough on` or `off` (no need to widen global passthrough to `all`).
   - Hidden/background windows still update the owning iTerm2 tab.
   - Detached sessions keep their stored state in tmux and sync on reattach (`client-attached`).
4. **Lifecycle Sync & Window Indicators** (`src/tmux_ai_status/core/client_sync.py`, `src/tmux_ai_status/tmux/`) perform delta sync on `client-session-changed`, clean up killed/dead panes (`pane-died` marks active runs `unknown` rather than false `done`), support explicit `ack`, and optionally render zero-polling `@ai_window_status` badges without touching `status-right`.

See [docs/adr/0001-routing-and-state-architecture.md](docs/adr/0001-routing-and-state-architecture.md) for the Phase 0 empirical findings and routing decisions.

---

## Installation

### Prerequisites

- macOS with iTerm2 supporting Session Status (`View > Toolbelt > Session Status`, enable **Show Status on Tabs**, and configure notifications for `done` / `error`).
- `tmux` (verified `3.6a`) and `python3` (`3.8+`, no third-party packages).
- At least one CLI with hook support (AGY, Codex CLI or Claude Code).

### 1. Local installation

From this repository directory:

```bash
# One-command default install: installs `tmux-ai-status` CLI into ~/.local/bin,
# links local config.yaml (if present), registers [98] tmux hooks on the running
# tmux server, and installs all detected providers (AGY / Codex / Claude)
./scripts/install.sh

# Or install a specific provider:
./scripts/install.sh --provider antigravity
./scripts/install.sh --provider codex
./scripts/install.sh --provider claude

# Install together with window badges and session titles
./scripts/install.sh --provider all --indicators --session-title
```

> **Codex CLI first-time trust**: Codex CLI skips newly added hooks by default until trusted. After installing, run `/hooks` inside Codex CLI to review and trust the `tmux-ai-status` hooks.

Alternatively, install the AGY plugin directly from the repository root:

```bash
agy plugin validate --strict .
agy plugin install .
```

Or build the self-contained AGY provider bundle manually:

```bash
python3 scripts/build_provider_bundle.py
agy plugin validate --strict dist/tmux-ai-status-antigravity
agy plugin install dist/tmux-ai-status-antigravity
```

### Multi-conversation titles

Reinstall the providers you use after updating the repository. Each installed bundle contains a copy of the code. Run the installer inside the target tmux server or pass `--socket`. To enable titles separately, use the following commands.

```bash
PYTHONPATH=src python3 -m tmux_ai_status.cli titles enable --mode compact
PYTHONPATH=src python3 -m tmux_ai_status.cli pane-titles enable
```

A format of `#S / #W` can show `backend [?1 ✓1 …2 ↻1] / auth`. The order is waiting `?`, failed `✗`, unread completion `✓`, running `…`, background `↻`, unknown `~`. A single visible task omits its count. Use `ack` to acknowledge completion or failure. Waiting remains visible until execution resumes. Idle and acknowledged entries are hidden by default.

- Each pane represents one main conversation and counts once in each session containing it, including hidden windows. Native iTerm2 splits with separate tmux clients have separate titles.
- Only explicit AGY `fullyIdle=false` reports count as background. JSON separates `counts.working` and `counts.background`. The native OSC 7501 indicator may still show `working` alongside the richer terminal title. Use a tab title that follows the session title if you previously set a fixed override.
- Choose `titles enable --mode compact`, `detailed` (Chinese labels), `progress` (completions / visible tasks), or `native` (no counts). Use `titles disable` to remove the title snippet. Pane borders are optional via `--pane-titles` or `pane-titles enable`. Undo with `pane-titles disable`.
- Claude Code uses `CLAUDE_CONFIG_DIR` or `~/.claude`. Installation detects versions and adds `StopFailure` from 2.1.78 and `Interrupt` from 2.1.335. Unknown versions use baseline hooks. On older versions, use `clear` to reset stale interrupted turns. Reinstall after upgrades and check `/hooks` in a fresh session.
- State records and diagnostic logs exclude prompts. Automatic window names may show prompt excerpts. Set `@ai-status-auto-rename off` to disable them. The optional model summarizer sends context to the configured service when enabled.

### 2. Optional TPM Integration (tmux hooks & window indicators)

Once hosted in a Git repository (the URL below is an example, not a published repo):

```tmux
set -g @plugin 'YOUR_GITHUB_USERNAME/tmux-ai-status'
set -g @ai-status-route 'auto'
set -g @ai-status-hooks 'on'
set -g @ai-status-window-indicators 'off'   # set 'on' to show window badges
set -g @ai-status-session-title 'on'
set -g @ai-status-title-mode 'compact'
set -g @ai-status-pane-titles 'off'
set -g @ai-status-show-provider 'off'
set -g @ai-status-show-background 'on'
set -g @ai-status-hide-acknowledged 'on'
set -g @ai-status-ascii 'off'
```

`tmux-ai-status.tmux` never modifies `~/.tmux.conf`, `status-right`, `allow-passthrough`, or existing user `[0]` hooks.

### 3. Existing Installation Migration

If you previously installed the standalone global hook `iterm2-tmux-status`, see [docs/migration.md](docs/migration.md). Quick commands:

```bash
python3 scripts/status.py --disable-legacy   # backs up hooks.json and disables only the legacy group
python3 scripts/status.py --enable-legacy    # rollback
```

---

## CLI Usage

Run via `PYTHONPATH=src python3 -m tmux_ai_status.cli <command>` (or `tmux-ai-status <command>` if installed via `pip install -e .`):

```bash
tmux-ai-status doctor                       # inspect tmux, clients, Route B eligibility, hooks, legacy hook
tmux-ai-status status                       # list all stored pane states
tmux-ai-status status --summary --json      # session/window aggregated summary in JSON
tmux-ai-status test                         # send working -> done for current pane
tmux-ai-status ack --pane %8                # mark done/error as acknowledged while keeping diagnostics
tmux-ai-status clear --pane %8              # remove stored state and send scoped OSC clear
tmux-ai-status sync                         # delta-sync stored state to attached iTerm2 clients
tmux-ai-status gc                           # clean up cached iTerm2 entries for dead/killed panes
tmux-ai-status hooks install|status|uninstall
tmux-ai-status indicators enable|refresh|disable
tmux-ai-status summarizer init|status|test   # optional async DeepSeek/OpenAI <=8-char window naming
tmux-ai-status notifier init|on|off|tones|status|set|test # bell suppression, lightweight tones, and TTS
```

### Optional Audio & TTS Notifier (Lightweight Tones + Layered Controls)

Replace raw terminal bells (`bell-action none`, restored on uninstall) with lightweight synthesized tones (`tone`), macOS system sounds (`sound`), or TTS (`tts` / `tone+tts` / `sound+tts` / `custom`), serialized via a per-user `flock` queue:

```bash
# Quick master toggle (preserves saved mode and TTS settings; defaults to `tone` on first use)
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier on
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier off

# List and preview distinct lightweight beep presets (done=rise, waiting=double, error=fall)
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier tones
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier test all --mode tone

# Layered policy: TTS in background, light tone in active window, or per-state mode overrides
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier set \
  --mode tts --foreground-mode tone --state-mode done=tone --state-mode error=tts

# Per-pane / window / session override via tmux option (off | silent | tone | sound | tts | inherit)
tmux set -w @ai-status-notify tone
tmux set -p @ai-status-notify off
```

### Optional Async DeepSeek / OpenAI-Compatible Window Summarizer

To automatically rename generic tmux windows (like `zsh`) to a concise <=8-character task summary using context (project name, conversation history, latest input) without blocking hooks:

```bash
PYTHONPATH=src python3 -m tmux_ai_status.cli summarizer init
# Edit ~/.config/tmux-ai-status/summarizer.json (0600): set "enabled": true and "api_key": "sk-..."
PYTHONPATH=src python3 -m tmux_ai_status.cli summarizer status
PYTHONPATH=src python3 -m tmux_ai_status.cli summarizer test "重构多任务状态管理"
```

API keys and prompts are never committed or written to logs; manually renamed windows are never overwritten.

For isolated AGY hook verification without AGY's built-in OSC 7501 output:

```bash
AGY_CLI_OSC7501=off agy
```

Match a status event marked `notify=queued` to its `notify` log entry using `pane`, `provider`, and `run_id`. A `cooldown` result means the worker suppressed playback. Notification logs omit window titles and speech text.

```bash
tail -n 30 ~/.gemini/config/agy-iterm-status-plugin.log
```

---

## State Mapping (Antigravity CLI)

| AGY Hook Event | Internal State | OSC 7501 State | Notes |
|---|---|---|---|
| `SessionStart` | `idle` | `idle` | Initializes pane |
| `PreInvocation` | `working` | `working` | Repeated calls in same turn are deduplicated (`[…]`) |
| `PreToolUse` (`ask_question`) | `waiting` | `blocked` | Agent is waiting for user answer (`[?]`, `unread=true`) |
| `PostToolUse` (`ask_question`) | `working` | `working` | User answered; resumes active turn (`[…]`) |
| `Stop` (normal + `fullyIdle=true`) | `done` | `done` | Turn ended, ready for review (`[✓]`, `unread=true`) |
| `Stop` (`fullyIdle=false`) | `background` | `working` | Async work still live; does not falsely report `done` |
| `Stop` (`ERROR` / `MAX_*` / error) | `error` | `error` | Failure or execution limit (`unread=true`) |
| `Stop` (`USER_CANCELED`, `fullyIdle=true`) | `idle` | `idle` | Canceled cleanly |
| `pane-died` (active run) | `unknown` | `clear` | Never guesses `done` on abrupt pane exit |
| Subagent event / outside tmux | ignored | — | Root agent state protected |

---

## Uninstall

```bash
./scripts/uninstall.sh --provider all --clear-state
```

---

## Development & Testing

Integration tests that simulate tasks use a temporary silent configuration. Call `isolate_notifications(self, self.tmpdir.name)` in `setUp` before starting the test tmux server. The test fails if it tries to launch a notification worker. Notifier tests mock playback and network requests.

```bash
# Run all unit, isolated tmux 3.6a, and clean-environment distribution tests
python3 -W default -m unittest discover -s tests -v

# Reproducible live iTerm2 3.7.10 verification (current tmux session only)
python3 scripts/phase0_iterm2_check.py

# Validate both root plugin and standalone provider bundle
agy plugin validate --strict .
python3 scripts/build_provider_bundle.py && agy plugin validate --strict dist/tmux-ai-status-antigravity
```
