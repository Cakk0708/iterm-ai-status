# ADR-0001：后台状态路由、独立任务 ID 与 tmux 状态存储选型（Phase 0）

- 状态：已采纳（Phase 0 实机验证完成）
- 日期：2026-12-25
- 关联计划：[tmux-ai-status-refactor-plan.md](../plans/tmux-ai-status-refactor-plan.md)

---

## 1. 验证环境与回归基线

所有结论均基于以下真实本地环境实测，而非文档推测：

| 组件 | 实测版本 / 状态 |
|---|---|
| 操作系统 | macOS（当前用户 UID `501`） |
| iTerm2 | `3.7.10`（通过 AppleScript 读取 `session.status` / `iterm2.waitingSessionCount` 客观校验） |
| tmux | `3.6a`（默认配置 `allow-passthrough on`，含 TPM / resurrect / continuum） |
| Antigravity CLI | `1.6.4`（`agy plugin validate --strict .` 通过） |
| Python | `3.10.10`（仅标准库） |
| 原生基线测试 | `tests/test_status.py`（6/6 通过，保留为回归测试基线） |

---

## 2. Phase 0 实测结果汇总

### 2.1 隔离 tmux 3.6a PTY 实验（自动化测试：`tests/test_phase0_tmux_routing.py`）

使用独立临时 socket（`tmux -L ... -f /dev/null`）和两个真实 PTY 外层 Client（Session A / Session B），在不修改用户默认 tmux Server 的前提下验证：

| 实验项 | 条件 | 实测结果 |
|---|---|---|
| 复现痛点 A | `allow-passthrough on`，向隐藏 Window Pane TTY 写 DCS OSC | Session A Client **未收到**；Session B 未收到 |
| 路线 A（全局 `all`） | `allow-passthrough all`，向隐藏 Window Pane TTY 写 DCS OSC | Session A Client **收到**解包后的 OSC；Session B **未收到** |
| 路线 B（显式 Client TTY） | `allow-passthrough off`，直接向 Session A 的 `client_tty` 写原始 OSC | Session A Client **收到**原始 OSC；Session B **未收到** |
| Linked Window 多 Session 路由 | 将隐藏 Window 链接至 Session A + B，按 `window_id` 汇总去重 `client_tty` | Session A、B Client **均收到** |
| Detached Session（无 Client） | `list-clients -t <session_id>` | 返回空列表，不报错 |
| Control Mode（`tmux -CC`） | 附加 `-CC` Client | `#{client_control_mode}` 为 `1`，可精确识别并拒绝 |
| 嵌套 tmux | 在外层 tmux Pane 中附加内层 tmux Client | 内层 `#{client_termtype}` 为 `tmux 3.6a`（`#{client_termname}` 为 `tmux-256color`），与 iTerm2（`iTerm2 3.7.10`）可清晰区分并拒绝 |
| Pane 级用户选项存储 | `set-option -p -t %id @ai_status_record <json>` | 读写精确；兄弟 Pane 和其他 Session 为空；`-pu` 精确清理 |
| Server 实例标识 | `#{pid}-#{start_time}` | 返回纯 ASCII 唯一标识（如 `4092-1798157683`） |
| 索引 Hook 隔离 | 已有 `[0]` 用户 Hook，注册/卸载 `[99]` 插件 Hook | `[99]` 正常触发，卸载 `[99]` 后 `[0]` 完好保留 |

### 2.2 真实 iTerm2 3.7.10 集成实验（可复现脚本：`scripts/phase0_iterm2_check.py`）

仅在当前 Session（`$10:iterm-ai-status`，Client `/dev/ttys000`）中创建临时隐藏窗口测试，并通过 AppleScript 只读校验其他已打开 Tab（`/dev/ttys008`、`/dev/ttys021`、`/dev/ttys026`）：

| 实验项 | 实测结果 | 跨 Tab 隔离 |
|---|---|---|
| 隐藏 Pane + `allow-passthrough on` 写 DCS `blocked` | `/dev/ttys000` 维持 `working`（痛点 A 实机复现） | 其他 Tab 无变化 |
| **路线 B**：隐藏 Pane 经 `/dev/ttys000` 写原始 OSC `blocked`（全局仍 `allow-passthrough on`） | `/dev/ttys000` 立即变为 `waiting`（`waitingCount=1`）；按 ID `clear` 后恢复 `working` | 其他 Tab 无变化 |
| **路线 A（单 Pane `all`）**：仅对临时隐藏 Pane 设 `allow-passthrough all` 写 DCS `blocked` | `/dev/ttys000` 立即变为 `waiting`（`waitingCount=1`） | 其他 Tab 无变化 |
| **多 ID 并存防覆盖**（痛点 B）：`task1=done` 后，`task2` 再次发送 `working` | `/dev/ttys000` 保持 `done`；仅清除 `task1` 后回落为 `working` | 其他 Tab 无变化 |
| **前缀清除**：设 `id=.../p0pref/child1:state=blocked`，发送 `id=.../p0pref:state=clear` | `child1` 被清除且回落为 `working`，未影响 AGY 自身状态 | 其他 Tab 无变化 |

---

## 3. 架构决策

### 决策 1：默认路由采用路线 B（显式 Client TTY 路由），保留受限后备路线

1. **默认路由（`auto` 优先）：路线 B（显式 Client TTY 路由，原始 OSC 7501）**
   - 流程：基于 `TMUX`（socket）与 `TMUX_PANE` 定位源 Pane -> 写入 Pane 级状态存储 -> 查询该 Pane 所属 Window 关联的全部 Session（兼容 linked window）-> 枚举各 Session 附加的 Client 并去重 -> 逐一校验安全性后直接向 `client_tty` 写入**非 DCS 包装的原始 OSC 7501**。
   - 选择原因：
     - **无需修改用户 `allow-passthrough` 配置**（`on` 甚至 `off` 均有效），不扩大后台程序任意转义序列透传权限。
     - **原生解决隐藏 Window 与多 Session 路由**，且跨 Tab 零污染。
     - **支持 Pane 关闭/退出后的状态清理**：Pane 销毁后其 `pane_tty` 已失效，路线 A 无法再发 `state=clear`，而路线 B 可直接向存活的 `client_tty` 发送清除指令。
   - 强制拒绝条件（满足任一即跳过该 Client，不写 TTY，记录诊断）：
     - `#{client_control_mode}` 不为 `0`（跳过 `tmux -CC`）。
     - `#{client_termtype}` 匹配 `tmux*` / `screen*` 或空/非支持终端（Phase 1 优先匹配 `iTerm2*`，避免向嵌套 tmux 发送原始 OSC）。
     - `client_tty` 不匹配合法本机 TTY 路径，或 `os.stat()` 非字符设备 / `st_uid != os.getuid()`。
     - 目标 Session 无任何附加 Client（Detached）：状态已持久化在 Pane 选项中，路由目标数为 `0`，留待 `client-attached` 同步。

2. **后备路由**：
   - **路线 C（受限可见 Pane DCS 后备）**：当 `route=auto` 且路线 B 因终端类型未知/嵌套而跳过，但源 Pane 本身可见（`window_active=1`）且 `allow-passthrough` 为 `on`/`all` 时，可退回向**源 Pane TTY** 写 DCS 包装 OSC 7501。**严禁退化为当前焦点 Pane**。
   - **路线 A（显式透传模式 `route=passthrough`）**：保留为显式配置项，供用户明确启用 `allow-passthrough all`（全局或 Pane 级）且路线 B 不可用的场景使用。

### 决策 2：OSC 7501 独立任务 ID 与命名空间规范

- 格式：`tmux-ai-status/s<server_pid>-<start_time>/pane-<pane_num>`
  - 示例：`tmux-ai-status/s4092-1798157683/pane-20`
  - 符合 iTerm2 OSC 7501 规则（1–8 段 `/` 分隔、每段 <= 32 字符、总长 <= 128 字节、仅含 `[A-Za-z0-9_.+-]`，剥离 `%`）。
- `title` 字段使用去控制字符、截断后的 UTF-8 Base64 编码（解码长度 <= 192 字节）。
- 单 Pane 清理发送 `id=<pane_task_id>:state=clear`；切 Session 或整 Server 清理可使用前缀 `id=tmux-ai-status/s<server_pid>-<start_time>:state=clear`（已实机验证只清除本插件命名空间下的子记录，不发送无 ID 全局 `clear`）。

### 决策 3：tmux 内部状态存储与 Hook 实现约束

- 第一版以 Pane 级用户选项 `@ai_status_record` 存储单条规范化 JSON（含 `schema_version`、`server_instance`、`session_id`、`window_id`、`pane_id`、`provider`、`run_id`、`state`、`sequence`、`updated_at`、`unread`、`reason`）。
- 同一 tmux Server 的状态读-改-写使用基于 socket 哈希的文件锁串行化，防止并发 Hook 写竞争。
- **Phase 1 传输层实测约束（Route B 稳定性压测发现）**：
  1. **活跃 `client_tty` 非阻塞写 `EAGAIN`**：当 tmux 正在高频刷新屏幕时，对 `client_tty` 使用 `O_NONBLOCK` 单次 `os.write()` 偶发返回 `Errno 35 (EAGAIN)`。传输层必须实现带总超时上限（如 400–500ms）的 `EAGAIN` / 短写重试循环，而非单次写入即失败；若持续超时则保留状态存储、记录传输错误，且不阻塞 Hook。
  2. **iTerm2 3.7.10 高频状态切换合并/节流**：在间隔 < ~0.5–1.0s 连续执行 `clear -> blocked` 时，无论是路线 A（DCS）还是路线 B（Client TTY），iTerm2 均可能丢弃/合并紧随其后的状态变更（200ms 间隔实测约 6/10 命中；1.2s 间隔实测 3/3 100% 命中）。因此 Phase 1/2 **必须只在真实状态迁移时发送，且 `sync` / 切换 Session 时采用差量更新**（只清理失效 ID、只下发变更 ID），避免无意义的全量清空后立刻重放。
- **Phase 2 Hook 实测避坑约定**（tmux 3.6a 实测发现）：
  1. 必须使用带独立索引的全局 Hook（如 `[99]` 或专用高位索引）追加与卸载，不得覆盖用户已有的 `[0]` Hook。
  2. `pane-exited` / `pane-died` 必须读取 `#{hook_pane}`（而非 `#{pane_id}`，后者指向当前活动 Pane）。
  3. `after-kill-pane` 的 `#{hook_pane}` 为空，需通过将已存储记录与 `list-panes -a` 差集比对完成垃圾回收。
  4. **禁止在 `run-shell` 的双引号内直接展开 `#{session_id}`**（`$0`/`$1` 会被 `sh` 解析为位置参数！）；应使用 `#{q:session_id}` 或仅传 `#{hook_client}`/`#{hook_pane}` 后在 Python 内通过 `tmux` 子进程查询元数据。

---

## 4. 尚未实机验证的边界与风险（后续 Phase 覆盖）

1. **远程 SSH + 本地 iTerm2 场景**：本次实测均为本机 macOS iTerm2 + 本地 tmux；SSH 远程运行 tmux 时，路线 B 的远端 `client_tty` 指向 SSH pty，是否能正确透传至本地 iTerm2 尚未实测（MVP 保持仅承诺本机普通 tmux）。
2. **macOS 系统通知中心在状态重放时的去重表现**：本次验证了 iTerm2 `session.status` 状态机与多 ID 并存，未单独测试重连重放 `done` 时 macOS 通知中心是否二次弹窗（将在 Phase 2 通知去重模块中实机验证）。
3. **iTerm2 Control Mode（`tmux -CC`）原生支持**：当前明确识别并安全跳过，不纳入 Phase 1。
