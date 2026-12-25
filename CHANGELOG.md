# Changelog

All notable changes to `tmux-ai-status` are documented in this file.

## [0.1.0] - 2026-12-25

Complete architectural refactor from the earlier single-provider `agy-iterm-status` v1.0.0 baseline into a multi-pane, provider-decoupled terminal task status manager.

### Added
- **Unified core package (`src/tmux_ai_status/`)** with zero third-party dependencies (Python 3.8+ standard library only) and `pyproject.toml`.
- **Independent per-pane OSC 7501 task IDs** (`tmux-ai-status/s<pid>-<start>/pane-<num>`), UTF-8 safe Base64 `title` encoding, and mandatory ID-scoped `state=clear` (prevents multi-pane status overwrite and never clears unrelated apps).
- **Explicit Client TTY routing (Route B, default in `auto`)**: resolves all sessions attached to a pane's window (including linked windows), validates local user-owned iTerm2 TTYs, handles macOS `O_NONBLOCK` `EAGAIN` retries, and delivers hidden-window completions without requiring `allow-passthrough all`.
- **Safety rejection paths**: skips detached sessions (retaining stored state), `tmux -CC` control mode (`client_control_mode != 0`), nested tmux/screen clients (`client_termtype`), and invalid/non-owned TTYs.
- **tmux pane-level state store**: stores normalized JSON in `@ai_status_record` (and derived `@ai_status`) with per-server `fcntl.flock` locking and server-instance isolation across tmux restarts.
- **Lifecycle management & visualization**:
  - Window/Session priority aggregator (`waiting > error > unread done > working > idle`).
  - Per-client delivery cache with delta sync on `client-session-changed` and `client-attached` (zero churn on unchanged resync).
  - Explicit `ack` command (clears unread highlight while preserving tmux diagnostics).
  - Dead-pane handling (`pane-died` marks active runs `unknown` rather than false `done`; `gc` cleans killed panes).
  - Optional, non-destructive tmux window indicators (`@ai_window_status`) that never modify `status-right`.
  - Managed tmux lifecycle hooks at dedicated index `[98]` (preserving user `[0]` hooks).
- **Distribution & migration**:
  - TPM plugin entrypoint (`tmux-ai-status.tmux`).
  - Standalone AGY provider bundle (`providers/antigravity/` + `scripts/build_provider_bundle.py`).
  - Idempotent helper scripts (`scripts/install.sh`, `scripts/uninstall.sh`, `scripts/doctor.sh`).
  - Architecture Decision Record (`docs/adr/0001-routing-and-state-architecture.md`) and migration guide (`docs/migration.md`).

### Changed
- `scripts/status.py` now delegates to the unified `tmux_ai_status` core while keeping full backward compatibility with root `hooks.json`, `--doctor`, `--test`, `--disable-legacy`, `--enable-legacy`, and existing v1.0.0 regression tests.

### Legacy Baseline
- **v1.0.0** (`agy-iterm-status`): initial AGY-only visible-pane DCS passthrough plugin with legacy `iterm2-tmux-status` hook migration.
