# tmux-ai-status

面向 **tmux + iTerm2**（OSC 7501 Program Status Protocol）的多 Pane、与 AI 厂商解耦的终端任务状态管理系统。

`tmux-ai-status` 在 tmux Pane 级用户选项（`@ai_status_record`）中独立持久化每个 AI 任务状态，为每个 Pane 分配独立的 OSC 7501 任务 ID，并将**后台/隐藏 Window** 的完成与异常状态直接路由到所属 Session 对应的本地 iTerm2 标签页——**无需开启全局 `allow-passthrough all`**，彻底解决多任务互相覆盖和后台窗口状态停滞的问题。

> **当前进度（`v0.1.0`）**：已完成 Phase 0–3，支持本机 macOS iTerm2 + 普通 tmux 下的 **Antigravity CLI（AGY）**。Codex CLI、Claude Code、Gemini CLI 属于 Phase 4 规划，**当前尚未实现**。

---

## 实测兼容矩阵

| 组件 | 实测版本 | 支持状态 |
|---|---|---|
| macOS | 本机 macOS | 已验证 |
| iTerm2 | `3.7.10`（会话状态 / OSC 7501） | 已验证 |
| tmux | `3.6a`（普通 tmux 模式） | 已验证 |
| Antigravity CLI（AGY） | `1.6.4` | 已验证（Phase 1–3） |
| Python | `3.10.10`（需 `3.8+`，仅标准库） | 已验证 |
| `tmux -CC`（Control Mode） | — | 显式识别并安全跳过 |
| 嵌套 tmux / GNU screen | — | 显式识别并安全跳过 |
| 远程 SSH + 本地 iTerm2 | — | 尚未实机验证 |
| Codex CLI / Claude Code / Gemini CLI | — | 计划中（Phase 4，未实现） |

---

## 核心架构与特性

1. **Provider 适配层**（[antigravity.py](src/tmux_ai_status/providers/antigravity.py)）：将 AI CLI 生命周期 Hook 规范化为统一 `StatusEvent`，过滤子 Agent、`fullyIdle=false` 保持运行态，不采集提示词、对话或工具输出。
2. **状态机与 Pane 级存储**（[state_machine.py](src/tmux_ai_status/core/state_machine.py)、[state_store.py](src/tmux_ai_status/core/state_store.py)）：以 tmux Pane 选项 `@ai_status_record` / `@ai_status` 为运行时事实来源，按 tmux Server 实例（`#{pid}-#{start_time}`）隔离，使用每 Server 文件锁防止并发竞争。
3. **显式 Client TTY 后台路由（路线 B，默认）**（[router.py](src/tmux_ai_status/core/router.py)）：按源 Pane 所属 Window 枚举所有关联 Session（兼容 Linked Window），校验本机当前用户 iTerm2 Client TTY 后发送带独立任务 ID（`tmux-ai-status/s<pid>-<start>/pane-<num>`）的原始 OSC 7501。
   - 在 `allow-passthrough on` 甚至 `off` 下即可送达后台 Window 状态；
   - Detached Session 完整保留状态，待重新附加时同步；
   - 遇到繁忙 TTY `EAGAIN` 自动带上限重试，传输失败不影响 tmux 内部状态存储。
4. **生命周期同步与可选窗口指示器**（[client_sync.py](src/tmux_ai_status/core/client_sync.py)、[status_line.py](src/tmux_ai_status/tmux/status_line.py)、[hooks.py](src/tmux_ai_status/tmux/hooks.py)）：
   - 切换 Session / 重连时执行差量同步（无变化零重放）；
   - `ack` 确认后消除未读高亮同时保留诊断记录；
   - `remain-on-exit` 异常退出标记 `UNKNOWN`（绝不误报完成），Pane 被杀后自动 GC；
   - 可选窗口徽章基于 `@ai_window_status` 零轮询渲染，**绝不触碰 `status-right`**（保留 `tmux-continuum`），托管 Hook 使用独立索引 `[98]` 不覆盖用户 `[0]` Hook。

详见技术决策记录 [docs/adr/0001-routing-and-state-architecture.md](docs/adr/0001-routing-and-state-architecture.md)。

---

## 安装与使用

### 前置条件

- macOS 与支持「会话状态」的 iTerm2（在「显示 → 工具箱 → 会话状态」中开启「在标签页上显示状态」，按需为 `done`/`error` 开启通知并授予 macOS 通知权限）。
- `tmux`（已验证 `3.6a`）与 `python3`（`3.8+`，无第三方依赖）。
- 支持原生 Hook 的 Antigravity CLI（`agy`）。

### 1. 本地安装（AGY Provider 插件 + 托管 tmux Hook）

在仓库根目录执行：

```bash
# 构建并安装独立 AGY Provider 插件 + 注册 [98] 托管 tmux Hook
./scripts/install.sh --provider antigravity

# 如需同时开启 tmux 窗口状态徽章（不修改 status-right）
./scripts/install.sh --provider antigravity --indicators
```

也可以直接从仓库根目录安装（兼容旧版路径）：

```bash
agy plugin validate --strict .
agy plugin install .
```

或手动构建完全自包含的 AGY Provider 分发包：

```bash
python3 scripts/build_provider_bundle.py
agy plugin validate --strict dist/tmux-ai-status-antigravity
agy plugin install dist/tmux-ai-status-antigravity
```

### 2. 可选 TPM 集成

仓库未来正式发布至 GitHub 后，可在 `~/.tmux.conf` 中使用（以下仓库地址仅为示例）：

```tmux
set -g @plugin 'YOUR_GITHUB_USERNAME/tmux-ai-status'
set -g @ai-status-route 'auto'
set -g @ai-status-hooks 'on'
set -g @ai-status-window-indicators 'off'   # 改为 'on' 开启窗口状态徽章
```

### 3. 旧版独立 Hook 迁移与回退

详见完整迁移手册 [docs/migration.md](docs/migration.md)。常用命令：

```bash
python3 scripts/status.py --disable-legacy   # 备份 hooks.json 并仅停用旧版 iterm2-tmux-status
python3 scripts/status.py --enable-legacy    # 回退启用旧版
```

旧版仍启用期间，新插件会自动跳过重复发送，不会造成同一 Pane 重复通知。

---

## 常用 CLI 命令

未全局安装时使用 `PYTHONPATH=src python3 -m tmux_ai_status.cli <命令>`（或 `pip install -e .` 后直接运行 `tmux-ai-status <命令>`）：

```bash
tmux-ai-status doctor                       # 检查 tmux、Client 路由资格、Hook 与旧版冲突
tmux-ai-status status                       # 查看各 Pane 当前记录状态
tmux-ai-status status --summary --json      # 按 Session/Window 聚合输出 JSON
tmux-ai-status test                         # 向当前 Pane 发送 working -> done 测试
tmux-ai-status ack --pane %8                # 确认已读（保留诊断、消除未读高亮）
tmux-ai-status clear --pane %8              # 清除 Pane 状态与对应 iTerm2 任务记录
tmux-ai-status sync                         # 向附加的 iTerm2 Client 执行差量同步
tmux-ai-status gc                           # 清理已退出/被杀 Pane 残留记录
tmux-ai-status hooks install|status|uninstall
tmux-ai-status indicators enable|refresh|disable
tmux-ai-status summarizer init|status|test   # 可选：接入 DeepSeek/OpenAI 异步生成 <=8 字窗口标题
```

### 可选：DeepSeek / OpenAI 兼容接口异步窗口标题总结

将通用 `zsh` 窗口结合项目名与对话上下文异步总结为 **8 字以内** 的改造目标，直接显示且不阻塞 Hook、不覆盖手动重命名的窗口：

```bash
PYTHONPATH=src python3 -m tmux_ai_status.cli summarizer init
# 编辑 ~/.config/tmux-ai-status/summarizer.json（权限 600）：填入 api_key 并将 enabled 设为 true
PYTHONPATH=src python3 -m tmux_ai-status.cli summarizer status
PYTHONPATH=src python3 -m tmux_ai_status.cli summarizer test "重构多任务状态管理"
```

API Key 仅保存在本机 `0600` 配置文件中，绝不入库、绝不写日志。

隔离验证（临时关闭 AGY 原生 OSC 7501 输出）：

```bash
AGY_CLI_OSC7501=off agy
```

诊断日志路径（仅包含状态、Pane、路由与结果元数据，不含提示词或对话内容）：

```bash
tail -n 30 ~/.gemini/config/agy-iterm-status-plugin.log
```

---

## 卸载

```bash
./scripts/uninstall.sh --clear-state
agy plugin uninstall tmux-ai-status-antigravity   # 或 agy-iterm-status
```

---

## 开发与验证

```bash
# 运行全部单元测试、隔离 tmux 3.6a 集成测试与干净环境分发测试
python3 -W default -m unittest discover -s tests -v

# 在当前 tmux 会话中复现真实 iTerm2 3.7.10 验证
python3 scripts/phase0_iterm2_check.py

# 严格校验根目录插件与独立 AGY 分发包
agy plugin validate --strict .
python3 scripts/build_provider_bundle.py && agy plugin validate --strict dist/tmux-ai-status-antigravity
```
