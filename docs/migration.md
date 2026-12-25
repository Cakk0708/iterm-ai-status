# Migration & Rollback Guide

This guide covers migrating safely from either:
1. The earlier standalone global AGY hook (`~/.gemini/config/hooks.json` group `iterm2-tmux-status`), or
2. The earlier `agy-iterm-status` v1.0.0 plugin.

No existing user tmux shortcuts, TPM plugins (`tmux-resurrect`, `tmux-continuum`), `status-right`, `allow-passthrough` settings, or iTerm2 preferences are overwritten during migration.

---

## 1. Migrating from Standalone Global Hook (`iterm2-tmux-status`)

While the legacy global hook group `iterm2-tmux-status` is still enabled, `tmux-ai-status` automatically detects it and skips duplicate status delivery so a pane never receives double notifications.

### Step 1: Install the new plugin (and optional tmux hooks)

From this repository directory:

```bash
# Build and install the standalone AGY provider plugin (plus managed tmux [98] hooks)
./scripts/install.sh --provider antigravity
```

Or install directly from the repository root if you prefer the root manifest:

```bash
agy plugin validate --strict .
agy plugin install .
```

### Step 2: Disable the legacy global hook safely

```bash
PYTHONPATH=src python3 -m tmux_ai_status.cli legacy --disable
# Equivalent compatibility command:
python3 scripts/status.py --disable-legacy
```

What this does:
- Verifies that `iterm2-tmux-status` matches the known earlier adapter (refuses to modify unknown hooks with the same name).
- Creates a timestamped backup `hooks.json.bak-<timestamp>` alongside `~/.gemini/config/hooks.json`.
- Sets only `"enabled": false` on `iterm2-tmux-status` without deleting the script or altering any other hook groups.

### Step 3: Restart AGY and verify

Wait for active AGY turns to finish, restart AGY inside tmux, and verify:

```bash
./scripts/doctor.sh
PYTHONPATH=src python3 -m tmux_ai_status.cli test
```

For isolated testing without AGY's built-in OSC 7501 emission:

```bash
AGY_CLI_OSC7501=off agy
```

---

## 2. Upgrading from `agy-iterm-status` v1.0.0

- Root `hooks.json` (`python3 ./scripts/status.py --hook`) now delegates directly to the new `tmux-ai-status` core (`src/tmux_ai_status/`).
- Re-installing the plugin or building the standalone `tmux-ai-status-antigravity` bundle upgrades existing panes seamlessly.
- You do **not** need to change `allow-passthrough on` to `all`: Route B delivers hidden-window completions directly to attached local iTerm2 client TTYs.

---

## 3. Enabling Optional tmux Lifecycle Hooks & Window Indicators

### Option A: Via TPM (when installed in `~/.tmux/plugins/`)

```tmux
# Example TPM config (replace with your published repository URL if hosted)
set -g @plugin 'YOUR_GITHUB_USERNAME/tmux-ai-status'
set -g @ai-status-route 'auto'
set -g @ai-status-hooks 'on'
set -g @ai-status-window-indicators 'on'
```

### Option B: Via local script (without editing `~/.tmux.conf`)

```bash
./scripts/install.sh --indicators
```

Managed hooks use dedicated index `[98]` (`client-attached[98]`, `client-session-changed[98]`, `after-kill-pane[98]`, `pane-exited[98]`, `pane-died[98]`) and never clobber existing `[0]` user hooks. Window indicators append only `#{?@ai_window_status, #{@ai_window_status},}` to `window-status-format` / `window-status-current-format` and never touch `status-right`.

---

## 4. Clean Uninstall & Rollback

### Uninstall managed tmux hooks and indicators

```bash
./scripts/uninstall.sh --clear-state
```

### Uninstall the AGY provider plugin

```bash
agy plugin uninstall tmux-ai-status-antigravity
# (or `agy plugin uninstall agy-iterm-status` if installed from repo root)
```

### Roll back to legacy standalone global hook

```bash
python3 scripts/status.py --enable-legacy
```

Then restart AGY after active tasks complete.
