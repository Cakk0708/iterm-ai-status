# tmux-ai-status

Multi-pane, provider-decoupled terminal task status management for **tmux** and **iTerm2** (OSC 7501 Program Status Protocol).

`tmux-ai-status` tracks each tmux pane's AI agent lifecycle independently inside tmux user options (`@ai_status_record`), assigns each pane a unique OSC 7501 task ID, and routes background/hidden-window completions directly to the owning session's local iTerm2 tab—without requiring `allow-passthrough all` and without cross-pane or cross-session status collisions.

> **Current status (`v0.1.0`)**: Phase 0–3 complete for **Antigravity CLI (AGY)** on local macOS iTerm2 + regular tmux. Additional providers (Codex CLI, Claude Code, Gemini CLI) are planned for Phase 4 and are **not yet implemented**.

---

## Verified Compatibility Matrix

| Component | Verified Version | Support Status |
|---|---|---|
| macOS | macOS (local) | Verified |
| iTerm2 | `3.7.10` (Session Status / OSC 7501) | Verified |
| tmux | `3.6a` (regular tmux mode) | Verified |
| Antigravity CLI (AGY) | `1.6.4` | Verified (Phase 1–3) |
| Python | `3.10.10` (requires `3.8+`, stdlib only) | Verified |
| `tmux -CC` (Control Mode) | — | Explicitly detected & safely skipped |
| Nested tmux / GNU screen | — | Explicitly detected & safely skipped |
| Remote SSH + local iTerm2 | — | Not yet verified |
| Codex CLI / Claude Code / Gemini CLI | — | Planned (Phase 4, not implemented) |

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
- Antigravity CLI (`agy`) supporting native lifecycle hooks.

### 1. Local Install (AGY Provider + Managed tmux Hooks)

From this repository directory:

```bash
# Build & install standalone AGY provider plugin + managed tmux hooks (index [98])
./scripts/install.sh --provider antigravity

# Optional: also enable tmux window status badges (never touches status-right)
./scripts/install.sh --provider antigravity --indicators
```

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

### 2. Optional TPM Integration (tmux hooks & window indicators)

Once hosted in a Git repository (the URL below is an example, not a published repo):

```tmux
set -g @plugin 'YOUR_GITHUB_USERNAME/tmux-ai-status'
set -g @ai-status-route 'auto'
set -g @ai-status-hooks 'on'
set -g @ai-status-window-indicators 'off'   # set 'on' to show window badges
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

Diagnostic log path (metadata only—no prompts, transcripts, or tool output):

```bash
tail -n 30 ~/.gemini/config/agy-iterm-status-plugin.log
```

---

## State Mapping (Antigravity CLI)

| AGY Hook Event | Internal State | OSC 7501 State | Notes |
|---|---|---|---|
| `SessionStart` | `idle` | `idle` | Initializes pane |
| `PreInvocation` | `working` | `working` | Repeated calls in same turn are deduplicated |
| `Stop` (normal + `fullyIdle=true`) | `done` | `done` | Turn ended, ready for review (`unread=true`) |
| `Stop` (`fullyIdle=false`) | `background` | `working` | Async work still live; does not falsely report `done` |
| `Stop` (`ERROR` / `MAX_*` / error) | `error` | `error` | Failure or execution limit (`unread=true`) |
| `Stop` (`USER_CANCELED`, `fullyIdle=true`) | `idle` | `idle` | Canceled cleanly |
| `pane-died` (active run) | `unknown` | `clear` | Never guesses `done` on abrupt pane exit |
| Subagent event / outside tmux | ignored | — | Root agent state protected |

---

## Uninstall

```bash
./scripts/uninstall.sh --clear-state
agy plugin uninstall tmux-ai-status-antigravity   # or agy-iterm-status
```

---

## Development & Testing

```bash
# Run all unit, isolated tmux 3.6a, and clean-environment distribution tests
python3 -W default -m unittest discover -s tests -v

# Reproducible live iTerm2 3.7.10 verification (current tmux session only)
python3 scripts/phase0_iterm2_check.py

# Validate both root plugin and standalone provider bundle
agy plugin validate --strict .
python3 scripts/build_provider_bundle.py && agy plugin validate --strict dist/tmux-ai-status-antigravity
```
