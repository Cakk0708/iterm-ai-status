# Codex CLI 适配、终端响铃静音与火山 TTS 3.0 语音播报总结

2026-12-26 · macOS · iTerm2 3.7.10 · tmux 3.6a · Codex CLI 0.180.0

## 改造背景

在完成 Antigravity CLI（AGY）的状态同步、窗口徽章与异步窗口标题总结后，实际多窗口使用中暴露出两类核心问题：

1. **Codex CLI 无法接入**：原架构仅注册了 AGY Provider；同时 `codex-cli 0.180.0` 通过共享后台守护进程（`codex app-server --managed-daemon`）执行生命周期 Hook，导致 Hook 子进程中的 `$TMUX_PANE` 指向 daemon 启动时的旧 Pane（可能已关闭或其他窗口），无法定位真实 Codex 窗口。
2. **阶段切换产生刺耳的系统“嘟”声**：tmux 默认 `bell-action any` 且 iTerm2 未勾选静音响铃时，AI CLI 阶段切换输出的原始终端响铃（BEL）会触发 macOS 默认错误提示音，且缺少可工程化配置的语义化提醒（如“xx 项目的 xx 任务已完成”）。

---

## 一、Codex CLI 原生 Provider 适配

### 1. 生命周期映射与子 Agent 过滤

新增 [codex.py](../src/tmux_ai_status/providers/codex.py) 与自包含入口 [entrypoint.py](../providers/codex/scripts/entrypoint.py)，对接 Codex CLI 原生 `~/.codex/hooks.json`（不改动 `~/.codex/config.toml` 中已有的 `notify` 配置）：

| Codex Hook 事件 | 内部状态 | 说明 |
|---|---|---|
| `SessionStart` / `SessionEnd` | `idle` | 会话启动/结束（`SessionEnd` 超时上限设为 `3s`） |
| `UserPromptSubmit` | `working` | 提取 `prompt`、`cwd` 与 `transcript_path` 供异步窗口标题总结 |
| `PreToolUse`（匹配交互提问工具） | `waiting` | 匹配 `request_user_input` 等交互提问工具，显示等待确认 |
| `PermissionRequest` | `waiting` | 审批等待，触发 `[?]` 徽章与 `waiting` 提醒 |
| `PostToolUse` | `working` | 审批/回答后立即恢复运行态 |
| `Interrupt` | `idle` | 用户主动中断不误报完成（超时上限设为 `3s`） |
| `Stop` | `done` / `error` | 正常结束标记 `done`，带 `error` 字段标记 `error` |
| `SubagentStart` / `SubagentStop` | 忽略 | 过滤子 Agent，不污染主 Pane 状态 |

- 支持解析 Codex Session JSONL（`response_item` / `message` / `role=user`），自动过滤 `<environment_context>`、`# AGENTS.md` 等系统模板，复用 DeepSeek 异步窗口总结能力。
- 安装器幂等写入/卸载 `~/.codex/hooks.json`，保留已有用户 Hook 并自动生成时间戳备份；独立运行包部署至 `~/.codex/hooks/tmux-ai-status`。
- 首次安装后需在 Codex CLI 中执行 `/hooks` 逐项信任启用对应事件。

### 2. 共享 Daemon 场景下的真实 Pane 绑定与路径兜底

- **问题根因**：`app-server-daemon` 为全局共享后台进程，所有 Codex 窗口触发 Hook 时均继承 daemon 自身的 `$TMUX_PANE`，导致 `failed to resolve pane context` 或多窗口串台。
- **解决方案**：在 [base.py](../src/tmux_ai_status/providers/base.py)、[client.py](../src/tmux_ai_status/tmux/client.py)、[codex.py](../src/tmux_ai_status/providers/codex.py) 与 [service.py](../src/tmux_ai_status/core/service.py) 中增加 `resolve_pane_id` 与 Pane 选项 `@ai_provider_session_id`：
  - 在前台触发的 `SessionStart` / `UserPromptSubmit` 阶段，优先匹配当前已附加客户端中处于激活状态且正在运行 `codex` 的真实 Pane，写入 `codex:<session_id>` 绑定；
  - 切走窗口后，后台触发的 `PermissionRequest`、`PostToolUse`、`Stop`、`Interrupt` 等事件通过 `session_id` 精准回查原 Pane，即使多个 Codex 窗口位于同一项目目录也不会串台。
- **二进制路径兜底**：[client.py](../src/tmux_ai_status/tmux/client.py) 在 `shutil.which("tmux")` 失败时自动回退检测 `/opt/homebrew/bin/tmux`、`/usr/local/bin/tmux` 等常见路径，避免 Hook 子进程精简 `PATH` 导致执行失败。

---

## 二、插件托管静音原始响铃

在 [status_line.py](../src/tmux_ai_status/tmux/status_line.py) 中新增 `silence_tmux_bell` / `restore_tmux_bell`：

- 启用窗口指示器或 `notifier` 时，自动将当前 `bell-action` 备份至 `@ai_prev_bell_action` 并设置为 `none`，从源头消除原始终端响铃引发的 macOS 默认错误短音及窗口名末尾的 `!` 标记；
- 卸载或通过 `notifier set --silence-bell off` 关闭时自动恢复原值，无需手动修改 `~/.tmux.conf`。

---

## 三、异步音频与火山豆包 Seed-TTS 3.0 语音播报

新增 [notifier.py](../src/tmux_ai_status/core/notifier.py)，并在 [service.py](../src/tmux_ai_status/core/service.py) 与 [cli.py](../src/tmux_ai_status/cli.py) 中完成接入：

### 核心特性

1. **零依赖直连火山引擎 Seed-TTS 3.0**：
   - 使用 Python 标准库调用 `POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming`（`X-Api-Key`、`doubao-seed-tts-3.0`、`mp3 24kHz`），通过 `afplay` 播放；
   - 支持按状态配置表达指令 `instructions`（如 `done` 轻松提醒、`waiting` 礼貌确认、`error` 冷静提示）；
   - 网络异常或未配置 Key 时可自动降级至 macOS 原生 `say`（`fallback_to_say` 可开关）。
2. **五种通知模式**：`silent`（纯静音）、`sound`（系统提示音 `Glass`/`Ping`/`Basso`）、`tts`（语音播报）、`sound+tts`（轻提示音 + 语音）、`custom`（通过 `stdin` JSON 对接自定义脚本）。
3. **语义化播报模板**：自动结合 Session 名与窗口任务名播报（如 `sensepad 的 手柄标识改造 任务已完成`）；若窗口为通用名称（如 `zsh`），自动退化为 `{session} 的 {provider} 任务已完成`。
4. **性能、并发与隐私保障**：
   - 仅在 `changed == True` 且命中 `notify_states`（默认 `done`、`waiting`、`error`）时触发，支持 `background_only` 开关；
   - 通过 Detached 后台 Worker（`_notify-worker`）异步执行，不阻塞 AI Hook 热路径；
   - 使用每用户 `audio.lock`（`flock`）串行排队播放，防止多窗口同时完成时叠音；内置 Pane 级冷却去重（默认 `3s`）；
   - 本地 MP3 缓存位于 `~/.cache/tmux-ai-status/tts/`（`0600` 权限，最多 64 条），相同播报内容零网络延迟直接命中；
   - 配置文件位于 `~/.config/tmux-ai-status/notifier.json`（`0600` 权限），API Key 不入库、不写日志、不回显明文。

---

## 四、常用命令速查

```bash
# 安装 Codex Provider（含自包含 bundle 与 ~/.codex/hooks.json）
./scripts/install.sh --provider codex

# 初始化火山 3.0 语音播报配置并静音原始 tmux 响铃
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier init --mode tts --tts-provider volc

# 配置火山 3.0 音色与 API Key（或直接编辑 ~/.config/tmux-ai-status/notifier.json）
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier set \
  --mode tts --tts-provider volc \
  --volc-voice "<音色ID>" --volc-api-key "<API_KEY>"

# 试听与查看状态
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier test done --session sensepad --window 手柄标识改造
PYTHONPATH=src python3 -m tmux_ai_status.cli notifier status
PYTHONPATH=src python3 -m tmux_ai_status.cli doctor
```

---

## 五、涉及文件与验证

- **新增模块与测试**：
  - `src/tmux_ai_status/providers/codex.py`、`providers/codex/scripts/entrypoint.py`
  - `src/tmux_ai_status/core/notifier.py`
  - `tests/test_codex_provider.py`、`tests/test_notifier.py`
- **更新模块**：
  - `src/tmux_ai_status/providers/base.py`、`src/tmux_ai_status/tmux/client.py`、`src/tmux_ai_status/tmux/status_line.py`
  - `src/tmux_ai_status/core/service.py`、`src/tmux_ai_status/cli.py`
  - `scripts/build_provider_bundle.py`、`scripts/install.sh`、`scripts/uninstall.sh`
  - `README.md`、`README.zh-CN.md`
- **验证结果**：单元测试（含 Codex 生命周期/daemon Pane 绑定/安装幂等、Notifier 配置/静音响铃/火山 3.0 流式解析/缓存命中/降级与队列冷却）全部通过，并在本机实测通过 Codex 多窗口自动总结与火山 3.0 语音播报。
