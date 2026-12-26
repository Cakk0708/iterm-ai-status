# iTerm2 多对话聚合标题改造总结

2026-12-26 · macOS · iTerm2 3.7.10 · tmux 3.6a

## 改造结果

同一个 tmux Session 中，多个 AI 对话可能分别在等待授权、执行任务或等待查看结果。原先只看 iTerm2 原生的 `working` 状态，无法判断有几个任务在运行，也容易漏看需要处理的对话。

现在，标签页标题在会话名后显示各状态的数量，保留当前窗口名。以 `后端项目 [?1 ✓1 …2 ↻1] / 登录鉴权` 为例，整个项目有 1 个对话等待输入、1 个已完成未读、2 个正在运行、1 个仍有后台任务，当前窗口是「登录鉴权」。

| 展示位置 | 统计范围 | 示例 |
|---|---|---|
| iTerm2 标签页标题 | 当前 tmux Session 的所有窗口，包括隐藏窗口 | `后端项目 [?1 ✓1 …2 ↻1] / 登录鉴权` |
| tmux 窗口徽章 | 当前窗口中的所有 Pane | `1:登录鉴权[?…]` |
| 可选 Pane 边框 | 单个对话的工具名与状态 | `claude [?]` |

原生 OSC 7501 继续按 Pane 发送状态和通知，因此 iTerm2 仍可能显示 `working`。新增计数显示在标题文字中。

## 统计规则

紧凑模式按以下顺序展示。只有一项可见任务时省略数字，例如 `[✓]`。没有可见任务时恢复原始标题。

| 符号 | 含义 | 何时消失 |
|---|---|---|
| `?` | 等待回答或审批 | 工具恢复执行或本轮结束 |
| `✗` | 执行失败 | 确认已读或开始下一轮 |
| `✓` | 已完成、未读 | 确认已读或开始下一轮 |
| `…` | 思考或执行中 | 收到下一次状态变化 |
| `↻` | 后台任务仍在运行 | 收到完成、停止或其他状态变化 |
| `~` | 状态未知，例如活动 Pane 异常退出后被保留 | 清除记录、移除 Pane 或收到新状态 |

- 每个 Pane 只统计一个主对话。共享窗口在每个关联 Session 中各计一次，同一窗口的徽章不会重复计数。
- 统计边界是 tmux Session。一个 iTerm2 标签页内若有多个原生分屏，各自连接的 tmux 客户端分别维护标题。
- `ack` 默认隐藏已确认的完成和失败项，保留诊断记录。等待输入的任务仍会显示，直到状态改变。
- 只有 AGY 明确报告 `fullyIdle=false` 时才单列后台状态。JSON 汇总中的 `counts.working` 与 `counts.background` 已分开，统计全部运行任务时需相加。

## 本次生效的关键配置

**窗口徽章和聚合标题是两个独立开关。** 本机已安装新版 AGY 和 Codex，但原配置只启用了 `@ai-status-window-indicators`，标题仍为 `#S / #W`。在 `~/.tmux.conf` 的插件配置段中，放在加载 `tmux-ai-status.tmux` 的 `run-shell` 之前，新增了这一行。

```tmux
set -g @ai-status-session-title 'on'
```

插件启动时会把 `@ai_session_status` 插入原有标题格式。本机运行时格式如下，无需把这段展开后的格式再写入配置文件。

```tmux
#S#{?@ai_session_status, #{@ai_session_status},} / #W
```

已安装新版的环境可以在目标 tmux 内、仓库根目录执行以下命令，立即启用标题并更新生命周期 Hook，无需重启会话。

```bash
./scripts/install.sh --session-title
```

安装脚本只更新当前 tmux 服务。要在重启后继续生效，需保留上述配置和插件加载语句。旧版独立安装包内含源码副本，升级时还需重新安装所用工具的 Provider，详见[中文安装说明](../README.zh-CN.md#1-本地安装)。

## 实现与兼容性

| 模块 | 主要改动 |
|---|---|
| [状态存储](../src/tmux_ai_status/core/state_store.py)与[聚合器](../src/tmux_ai_status/core/aggregator.py) | 一次读取所有 Pane，按实时归属去重并聚合。提供 `compact`、`detailed`、`progress`、`native` 四种标题模式 |
| [标题渲染](../src/tmux_ai_status/tmux/titles.py)与[窗口徽章](../src/tmux_ai_status/tmux/status_line.py) | 只写入发生变化的显示值，保留用户标题和 `status-right`。可选显示工具名、Pane 边框和 ASCII 符号 |
| [生命周期 Hook](../src/tmux_ai_status/tmux/hooks.py) | 新增窗口链接、解除链接和布局变化事件，共 8 个托管 Hook，沿用索引 `[98]` |
| [tmux 客户端](../src/tmux_ai_status/tmux/client.py) | 使用 `tmux -u`，避免精简的 Hook 环境把中文和状态符号读成下划线 |
| [Claude Code 适配器](../src/tmux_ai_status/providers/claude.py)与[Hook 配置管理](../src/tmux_ai_status/providers/managed_hooks.py) | 按版本注册事件，合并并备份已有配置，卸载时保留其他 Hook |

本机正式环境启用了 AGY 1.6.4 和 Codex CLI 0.180.0。Claude Code 2.1.7 已完成隔离安装及模拟事件验证，未在本机正式配置中启用。Claude Code 从 2.1.78 起注册 `StopFailure`，从 2.1.335 起注册 `Interrupt`。旧版中断后可能暂时保留运行状态。

## 验证结果

- 本次改造完成时，62 项自动化测试全部通过，覆盖混合工具、共享窗口、状态确认、关闭 Pane、配置恢复和非 UTF-8 环境。
- 三款工具的独立安装包通过模拟 Hook 联合验证。隔离的 iTerm2 窗口实际显示 `[?1 ✓1 …1 ↻1]`，确认完成项后变为 `[?1 …1 ↻1]`，等待项恢复后变为 `[…2 ↻1]`。未进行三家真实模型的并发调用。
- 正式启用后，逐一读取三个实际 iTerm2 标签页标题，分别确认显示 `[✓]`、`[✓2]` 和 `[…2]`，用户确认生效。

## 排查与回退

在目标 tmux 内、仓库根目录执行以下只读检查。

```bash
PYTHONPATH=src python3 -m tmux_ai_status.cli status --summary
PYTHONPATH=src python3 -m tmux_ai_status.cli hooks status
tmux show-options -gv set-titles
tmux show-options -gv set-titles-string
tmux list-sessions -F '#{session_name} #{@ai_session_status}'
```

1. 没有任务记录时，检查对应 CLI 的 Hook 是否已安装并启用。Codex 首次安装后可在 `/hooks` 中检查信任状态。
2. 有可见任务但无计数时，检查 `set-titles` 是否为 `on`、运行时格式是否包含 `@ai_session_status`，以及标题模式是否设为 `native`。可用 `PYTHONPATH=src python3 -m tmux_ai_status.cli titles refresh` 重新计算。
3. tmux 已有计数而标签页未显示时，检查 iTerm2 是否手动设置了固定标题，并让标签页跟随会话标题。

只回退聚合标题时，将 `~/.tmux.conf` 中的 `@ai-status-session-title` 改为 `off`，再在当前服务执行以下命令。窗口徽章、Pane 状态记录和原生通知会保留。

```bash
tmux set-option -g @ai-status-session-title off
PYTHONPATH=src python3 -m tmux_ai_status.cli titles disable
```

相关文档包括[迁移与回退指南](migration.md)及[后台路由与状态存储决策](adr/0001-routing-and-state-architecture.md)。
