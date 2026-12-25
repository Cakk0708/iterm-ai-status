# tmux-ai-status：多 AI CLI 任务状态管理重构计划

- 文档版本：v1.0
- 制定日期：2026-12-25
- 建议项目名称：`tmux-ai-status`
- 当前阶段：需求分析、架构设计及可执行开发计划
- 第一阶段 Provider：Antigravity CLI（AGY）
- 第一阶段终端：macOS iTerm2 + 普通 tmux 模式

> 本文可直接作为项目的开发计划交给 Codex CLI 或其他编程 Agent。应先审阅现有仓库结构、配置和测试，再按阶段实施；不要在未验证兼容性前直接替换用户现有环境。

---

## 1. 项目背景与改造原因

开发者日常使用 iTerm2 + tmux 同时管理多个开发项目和 AI 编程任务。一个物理 iTerm2 Tab 可能连接一个 tmux Session，而该 Session 内包含多个 Window，每个 Window 又可能包含一个或多个 Pane。

典型使用方式：

```text
iTerm2 Tab：ai
└── tmux Session：ai
    ├── Window 0：codex
    ├── Window 1：agy
    ├── Window 2：agy
    └── Window 3：zsh
```

开发者可以在 Window 1 提交 AI 任务，立即切换到 Window 2 或 Window 3 继续工作，希望后台任务完成、异常或需要人工介入时得到通知，而不需要逐个切换窗口检查。

已有 AGY 专用实现完成了从 AI 生命周期 Hook 到 iTerm2 状态通知的基本联动，但它是基于单个任务、单个可见 Pane 的假设设计的。在多窗口、多任务的真实工作场景中，出现状态无法更新及互相覆盖的问题，因此需要将其从单一 Provider 的透传脚本重构为通用的多任务状态管理系统。

### 1.1 已完成并验证的能力

| 能力 | 状态 |
|---|---|
| tmux Session 保存与恢复 | 已在用户环境验证 |
| tmux Session / Window 名称同步到 iTerm2 标签页 | 已验证 |
| 手动封装 OSC 7501 后通过 tmux 透传 | 已验证 |
| iTerm2 显示 Working / Done 并发送状态通知 | 已验证 |
| AGY 的 SessionStart、PreInvocation、Stop Hook | 已注册且真实任务联动成功 |
| 多个不同 Pane 分别产生 AGY Hook 日志 | 已验证 |
| AGY 原生插件包及官方严格校验 | 已开发、通过校验和独立环境安装测试 |
| AGY 原生 OSC 7501 在普通 tmux 中直接更新状态 | 用户实测未成功 |
| 不可见 Window 的任务完成状态能够到达正确 iTerm2 Tab | 原机制存在缺陷；`all` 配置及新路由方案尚需验证 |
| 通用 Codex CLI、Claude Code 等 Provider | 尚未实现 |

已知测试环境：

| 组件 | 已核对版本 |
|---|---|
| iTerm2 | 3.7.10 |
| tmux | 3.6a |
| Antigravity CLI | 1.6.4 |
| Python | 3.10（可用） |

现有实现基线为 `agy-iterm-status.py` 及 `agy-iterm-status-plugin` v1.0.0。原插件的 `scripts/status.py` 中，`osc_packet(state)` 构造 DCS 包装的 OSC 7501，`emit(state)` 根据 `TMUX_PANE` 获取源 Pane TTY 并写入指令。现有数据包不含独立任务 ID，也没有 tmux 内部状态存储层。

### 1.2 核心痛点

#### 痛点 A：后台 Window 完成任务后，iTerm2 状态停留在 Working

实际复现：

1. 在 Window 1 中启动 AGY 并提交任务。
2. iTerm2 当前标签页显示 Working。
3. 切换至同一 Session 下的 Window 2 或 Window 3。
4. Window 1 的 AI 任务完成。
5. AGY `Stop` Hook 产生了 `done` 日志，但 iTerm2 仍显示 Working，或者无法按期显示完成状态。

根因分析：

- 当前配置文件中为 `set -g allow-passthrough on`。
- tmux 的 `on` 只允许可见 Pane 透传；`all` 才允许不可见 Pane 透传。
- Hook 日志中的 `sent` 只证明脚本成功向 Pane TTY 写入，并不等于外层终端已收到或已显示。
- 普通 tmux 的多个 Window 共用一个外层终端，后台 Pane 的状态输出与当前显示的 Pane 是两个不同的概念。

短期可尝试 `tmux set -g allow-passthrough all`，但这不是最终架构：它扩大了后台程序的控制序列透传权限，且独立任务身份、跨 Session 路由及重新同步问题依然存在。此前已建议进行后台测试，但尚无明确测试通过的反馈；应在真实环境中补充验证。

#### 痛点 B：多 AI 任务状态互相覆盖

初版发送示例：

```bash
printf '\033Ptmux;\033\033]7501;state=working:app=agy\007\033\\'
```

指令没有 `id` 字段，多个任务都会写入 iTerm2 同一份程序级状态，而不是独立记录。

例如 Window 1、Window 2 都在工作，Window 1 先完成后，Window 2 再次发送 Working，会覆盖表面上的完成提示。单一标签页状态无法表达「一个已完成、另一个仍在运行」。

#### 痛点 C：缺少可恢复、可查询的状态存储

现有实现把 iTerm2 当作唯一状态展示载体。这导致：

- 终端没有连接、Pane 不可见或传输失败时，状态可能丢失。
- 切换 Window、切换 Session 或重新连接后，不能根据真实任务状态恢复显示。
- 无法通过 tmux 状态栏识别具体哪个 AI Window 已完成。
- Pane 关闭、Agent 中断或异常退出后，可能留下旧的 Working 状态。
- 没有区分成功写入终端、消息到达终端和状态实际渲染三个阶段。

#### 痛点 D：架构绑定 AGY，后续扩展成本高

项目名称、状态包及生命周期解析都直接绑定 `agy`。如果为 Codex CLI、Claude Code、Gemini CLI 等重复复制整套代码，将产生重复协议实现、不同的通知规则和难以维护的安装流程。

#### 痛点 E：换电脑时需要重复配置

现有流程涉及手动配置 Hook、Python 路径、tmux 透传、iTerm2 消息通知及旧版本迁移。原生 AGY 插件已经减少了其中一部分工作，但尚未形成可由统一项目分发、升级、诊断及卸载的解决方案。

---

## 2. 改造目标

### 2.1 产品目标

建设一个独立于 AI 厂商的终端任务状态管理系统，让开发者在不切回原 Window 的情况下，获知对应 AI 任务是否仍运行、已完成、异常或需要人工参与。

第一版重点解决普通 tmux 多 Window / 多 Pane 中的 AGY 真实场景，不以增加全部 Provider 数量代替底层可靠性建设。

### 2.2 功能目标

| 编号 | 目标 | 优先级 |
|---|---|---|
| G01 | 每个 tmux Pane 拥有独立状态；避免多任务互相覆盖 | P0 |
| G02 | 同一 Session 下后台 Window 完成后，向正确 iTerm2 Tab 发送更新及通知 | P0 |
| G03 | tmux 内部可查询各 Pane 的真实状态，不依赖终端是否收到通知 | P0 |
| G04 | 其他项目或 Session 的状态不应污染当前 Tab | P0 |
| G05 | 保留现有 AGY Provider 功能及旧 Hook 迁移能力 | P0 |
| G06 | 支持 Session / Window 状态汇总、tmux 状态栏提示 | P1 |
| G07 | 切换 Session、重新连接、Pane 关闭时正确同步和清理状态 | P1 |
| G08 | 支持通用 Provider 注册与独立安装、升级、诊断 | P1 |
| G09 | 适配 Codex CLI、Claude Code 等工具 | P2 |
| G10 | 探索其他符合条件的终端及系统通知后端 | P2 |

### 2.3 非功能目标

- 可移植：不绑定用户本机用户名、绝对路径或项目目录。
- 轻量：第一版使用 Python 标准库，不依赖数据库、Web 服务、常驻轮询服务。
- 安全：不读取或传输 AI 提问、对话、工具输出、凭据；不误写其他用户或无关的终端设备。
- 可靠：Hook 异常不能阻断 Agent 正常执行；状态存储成功与通知失败分别处理。
- 可维护：Provider 与终端输出驱动解耦；核心状态逻辑可以单元测试。
- 兼容：保留用户已有 tmux 快捷键、名称同步、TPM 和 tmux-resurrect / continuum 配置。
- 性能：普通状态事件在正常本机环境中目标处理耗时低于 300 ms（p95，作为基准目标而非已测结果）；单次 Hook 应有明确超时，不等待长任务结束。

### 2.4 本阶段不做

- 不实现 AI 任务调度、自动输入、权限自动批准或进程恢复。
- 不承诺 tmux Session 恢复后，重启前的 AI 任务仍在运行。
- 不把 iTerm2 的 Ready / Done 等视觉状态当作任务结果正确性的证明。
- 不根据 PreToolUse 猜测 AGY 是否正等待授权。
- 不默认启用对所有后台 Pane 的广泛转义序列透传权限。
- 不修改或重建用户现有 iTerm2 配色、快捷键及其他应用配置。
- 不在第一版同时开发所有 AI 工具。

---

## 3. 术语与状态模型

### 3.1 对象关系

| 对象 | 说明 |
|---|---|
| tmux Server | 管理多个 Session、Window、Pane 与 Client |
| Session | 项目级或工作区级容器 |
| Window | Session 内的任务窗口 |
| Pane | 实际执行 AI CLI 的终端单元，作为第一版状态粒度 |
| Client | 附加到 tmux Session 的外层终端连接 |
| iTerm2 Tab | 普通 tmux 模式下通常对应一个 tmux Client，可显示多任务状态汇总 |
| Provider | 某一 AI 工具的生命周期事件适配器 |
| Terminal Driver | 负责输出状态与通知的一类终端适配器 |

补充约束：普通 tmux 的 Window 不等同于 iTerm2 Tab；tmux Window 可以链接到多个 Session。状态来源以 Pane 为准，不以当前焦点窗口为准。

### 3.2 统一状态模型

| 内部状态 | 含义 | OSC 7501 状态 |
|---|---|---|
| IDLE | 当前无正在执行的工作 | idle |
| WORKING | 正在调用模型或执行任务 | working |
| WAITING | 有确切证据表明需要用户输入、授权或登录 | blocked |
| BACKGROUND | Agent 主轮次已结束，但已知异步任务还未完成 | working（第一版兼容映射） |
| DONE | 当前任务轮次已结束，结果待查看 | done |
| ERROR | 任务异常退出或触发执行限制 | error |
| UNKNOWN | 状态来源不确定、进程异常退出或快照已过期 | idle 或 clear；内部保留诊断状态 |
| CLEARED | Pane 已不存在，清除输出记录 | clear |

说明：

- DONE 表示本轮结束，而非结果业务正确。
- 对于 AGY 的 `fullyIdle=false`，不得误报 DONE。若之后没有官方完成事件，保持 BACKGROUND/WORKING 并提供诊断；不得仅靠超时将其标记成功。
- AGY 当前原生 Hook 未提供可靠的专用等待授权事件，继续使用 AGY 固有通知；其他 Provider 可在确有等待事件时上报 WAITING。
- 用户主动取消且完全空闲时转为空闲；异常中断、丢失进程等不应凭空报成功。
- 已完成/异常需支持确认 (ack)；确认只影响展示或未读标记，不应删除最后结果诊断。

---

## 4. 目标架构

```mermaid
flowchart TD
    A[AGY lifecycle hooks] --> P[Provider Adapter]
    B[Codex CLI hooks - future] --> P
    C[Claude Code hooks - future] --> P
    P --> E[Normalize StatusEvent]
    E --> S[tmux Pane State Store]
    S --> R[Session Aggregator / Client Router]
    S --> W[Window Status Renderer]
    R --> T[iTerm2 OSC 7501 Driver]
    R --> D[Optional Notification Driver]
    T --> U[iTerm2 Session Status / Tab]
    W --> V[tmux Status Line]
```

核心原则：**先记录真实状态，再路由和展示；传输失败不得导致真实状态丢失；每个任务身份独立。**

建议目录结构（按现有仓库实际结构调整，不要求机械创建不存在的模块）：

```text
tmux-ai-status/
├── pyproject.toml
├── README.md
├── README.zh-CN.md
├── CHANGELOG.md
├── tmux-ai-status.tmux
├── src/
│   └── tmux_ai_status/
│       ├── cli.py
│       ├── models.py
│       ├── core/
│       │   ├── state_machine.py
│       │   ├── state_store.py
│       │   ├── aggregator.py
│       │   └── router.py
│       ├── tmux/
│       │   ├── client.py
│       │   ├── hooks.py
│       │   └── status_line.py
│       ├── terminals/
│       │   ├── osc7501.py
│       │   └── iterm2.py
│       └── providers/
│           ├── base.py
│           └── antigravity.py
├── providers/
│   └── antigravity/
│       ├── plugin.json
│       ├── hooks.json
│       └── scripts/
│           └── entrypoint.py
├── scripts/
│   ├── install.sh
│   ├── uninstall.sh
│   └── doctor.sh
└── tests/
    ├── unit/
    ├── integration/
    └── fixtures/
```

安装形态建议：通用项目名称 `tmux-ai-status`；AGY 专用分发包可使用 `tmux-ai-status-antigravity`，以后其他 Provider 使用对应后缀。不要把 AGY Provider 强制视为整个项目。

AGY 原生插件要求 relative path Hook 命令及包内可用的脚本。必须解决共享核心模块的分发问题，可选构建时将核心代码复制到各 Provider 发布包，或以可安装 Python 包的方式明确依赖并实现检测。禁止让原生插件直接依赖开发仓库中不随插件复制的绝对路径。

---

## 5. 核心技术设计

### 5.1 状态数据结构

建议规范化结构（示例，不代表现有 API）：

```json
{
  "schema_version": 1,
  "server_instance": "s12345",
  "session_id": "$1",
  "window_id": "@3",
  "pane_id": "%8",
  "provider": "antigravity",
  "run_id": "local-generated-id",
  "state": "working",
  "sequence": 7,
  "updated_at": "2026-12-25T09:00:00+08:00",
  "unread": false,
  "reason": null
}
```

- 状态身份以 Server 生命周期内的 Pane ID 为核心；Session / Window ID 用于路由及展示。
- 不以项目名、当前窗口名或 iTerm2 标签序号作为唯一身份。
- 用 Server 实例 ID 避免不同 tmux Server 或重启后 Pane ID 重用。
- 同一 Pane 的重复 PreInvocation 不应创建新任务或重复通知。新的独立工作轮次应生成新的 run_id。
- Provider 提供可靠轮次 ID 时可用来拒绝过期事件；否则由核心状态机生成，并限制跨轮次并发写入行为。
- 事件乱序、重复 Stop、子 Agent Stop、旧事件迟到必须明确处理，避免较旧状态覆盖更新状态。
- 不存储 Prompt、Token、邮箱、对话内容、完整命令或原始 Hook JSON。只允许必要字段及脱敏诊断原因。

### 5.2 tmux 状态存储

建议使用 Pane 级 tmux 用户选项（例如 `@ai_status`、`@ai_status_record`）作为第一版运行时事实来源。

候选操作：

```bash
tmux set-option -p -t '%8' @ai_status working
tmux show-options -p -v -t '%8' @ai_status
```

实际命令和字段需在目标 tmux 3.6a 环境进行集成校验，尤其检查继承选项、并发及多 Server socket。

约束：

- 对每个 Pane 独立读取、更新和删除。
- 优先保存单一 JSON 记录，减少多个拆分字段更新导致不一致；如需状态栏高效读取，可额外维护派生字段。
- 在同一 Server 的读-改-写过程中遵循串行化或使用每 Server 锁，避免不同 Hook 进程竞争。
- 不依赖当前 client、current-window 或当前焦点 Pane。
- tmux 状态属于 Server 生命周期内的运行时持久化，不等同于磁盘永久持久化。Server 重启后不得恢复假的 WORKING；必要时以 UNKNOWN/IDLE 重新初始化。
- 如存在脱离状态的历史事件，需要可清理的有界缓存，不引入无限增长日志或外部数据库。

### 5.3 OSC 7501 独立任务记录

为每个 Pane 生成符合 OSC 7501 协议的 ID，例如：

```text
tmux-ai-status/s12345/pane-8
tmux-ai-status/s12345/pane-20
```

使用纯 ASCII 安全字符；原始 tmux Pane ID 中的 `%` 不直接写入 OSC 的 ID。不要包含任意用户输入。

示例：

```bash
# Pane 8 starts
printf '\033Ptmux;\033\033]7501;id=tmux-ai-status/s12345/pane-8:state=working:app=agy\007\033\\'

# Pane 20 starts
printf '\033Ptmux;\033\033]7501;id=tmux-ai-status/s12345/pane-20:state=working:app=agy\007\033\\'

# Pane 8 completes independently
printf '\033Ptmux;\033\033]7501;id=tmux-ai-status/s12345/pane-8:state=done:app=agy\007\033\\'
```

同一 pane ID 的后续状态只更新该记录。可附加经长度限制和控制字符过滤的 Base64 UTF-8 title，展示 Session / Window / Provider，方便辨认完成任务。

iTerm2 自身能够存储多个 ID，并按 blocked、error、done、working、idle 的优先级显示最紧急状态。预期的含义是「当前 Tab 关联的任务中有需要关注的状态」，而不是「当前可见 Window 的唯一真实状态」。

需要特别处理：
- iTerm2 可能在用户键入时将 done/error 标记为已查看。这不应反向删除 tmux 中对应 Pane 的真实结果。
- 新 shell prompt 或程序退出可能清除部分原生记录；应通过状态存储及必要的重新同步补足。
- iTerm2 有记录数量及协议长度限制，应主动清理失效记录，限制 title/message。
- 清理时用应用自己的命名空间与具体 ID；不要发送无 ID 的全局 clear 导致其他应用记录被删除。

### 5.4 通知路由：解决后台 Window 的关键

必须将「事件所属 Pane」与「输出应到达的外层 Client」区分开。

推荐流程：

1. 从可信环境变量 `TMUX` 和 `TMUX_PANE` 获取 Server socket 和源 Pane 身份。
2. 向该 Server 查询源 Pane、Window、所属 Session；身份不合法或 Pane 不存在则安全退出。
3. 将状态先写入该 Pane 的用户选项。
4. 找出附加于关联 Session 的 Client；对于链接到多个 Session 的 Window，显式计算关联集合并去重。
5. 选择可安全输出的终端驱动，将同一任务 ID 及状态送到正确 Client。
6. 记录状态入库成功、路由目标数量、发送成功/失败及原因；失败时保留状态供查询和后续同步。

实现路线与决策门槛：

| 路线 | 作用 | 约束及风险 |
|---|---|---|
| A：现有 Pane DCS + `allow-passthrough all` | 最小改动，可快速验证隐藏 Pane 是否可更新 | 仅作为可信环境显式选择；可能造成非目标 Client 影响，必须验证多 Tab/Session 隔离 |
| B：显式 Client 路由 | 按所属 Session 枚举 Client，在确认目标 tty 后向外层终端发送原生 OSC，避免依赖不可见 Pane | 推荐优先做小型技术验证；不能把直接写入 Client TTY 的可行性假定为已证实 |
| C：受限 DCS 后备路由 | 在 B 不可用时，通过已验证的对应 Session 可见 Pane 或终端集成 API 发送 | 只有确定目标且不污染其他 Client 时才允许使用，禁止退化为当前焦点 Pane |

路线 B 的技术验证要求：

- 在本地 Mac 的普通 tmux 模式中，验证 `list-clients` 的目标 Session 过滤及 `client_tty` 字段。
- 仅对 tmux Server 返回、属于当前系统用户的合法 TTY 字符设备写入状态控制序列；开启时使用非控制终端及非阻塞模式，并限制输出内容。
- 本地普通 iTerm2 Client 使用原生 OSC 7501；如果通过 Pane TTY 才使用 tmux DCS 封装，禁止混淆两种数据包。
- 明确处理 control mode（`tmux -CC`）、嵌套 tmux、SSH、不同 Server 和无 Client 场景。MVP 仅保证验证通过的普通本地 tmux 模式；未支持的模式应安全跳过而不是向错误 TTY 写入。
- 如果 B 不满足跨 Session 隔离和稳定性要求，不应直接升级为默认；先完成 A/C 的可验证实现并明确限制。

对于不附加任何 Client 的 Session：继续更新存储，但不能承诺此时 iTerm2 会弹出状态通知。可在重新连接时同步；未来可选独立桌面通知后端覆盖真正 detached 场景。

### 5.5 Session / Window 汇总、切换与清理

- iTerm2 Tab：使用原生独立任务 ID 显示相关 Session 的多个任务记录；不要每次刷新都用一个全局状态覆盖它们。
- tmux Window：根据该 Window 中各 Pane 的真实状态，生成窗口级状态图标及计数。建议优先级为等待 > 错误 > 未读完成 > 工作中 > 空闲。
- tmux Session：提供汇总统计，包括运行、等待、完成未读、错误数量。
- 切换 Window：无需重新生成所有任务状态；必要时对当前 Client 做差量检查。
- 切换 Session：清除该 Client 上属于原 Session 且不再关联的本插件 ID，再同步新 Session 的记录。
- 重新附加 Client：读取其当前 Session 的存储快照，刷新有效记录。
- Pane / Window 被移除或 Agent 进程退出时：清理本插件对应记录；未收到完整生命周期结束的任务标记 UNKNOWN 或清除。不得猜测完成。
- `remain-on-exit` 等配置需考虑 pane dead 与 pane removed 两种不同情况；如果正常退出事件不可观测，提供垃圾回收/诊断命令。

tmux 事件候选：`client-attached`、`client-session-changed`、Session 活动 Window 变化、Pane 关闭或退出相关 Hook（具体事件名称、格式变量、注册语法须在 tmux 3.6a 上确认）。不得覆盖用户/其他插件已有的同名 Hook，需使用可识别的索引或命名管理方式追加并支持精确卸载。

### 5.6 通知去重与确认

- 默认仅在状态实际转换时发送，例如 working -> done、working -> error、working -> waiting。
- 不因每一次 PreInvocation、状态查询或轮询重复通知。
- 同一 Pane 的 run_id 与事件版本可用于去重；每个 Client 保存最近已发送状态/版本（必须明确生命周期）。
- 新 Client 或必要重连允许状态快照重放；同一事件重放是否触发系统通知需测试。原生 iTerm2 通知由终端控制，不承诺跨所有 Client 严格恰好一次；如需严格全局去重，单独实现通知驱动并明确与 iTerm2 Notify 的互斥设置。
- 用户确认机制：第一版提供显式 `ack` 命令；新工作轮次自动替换上一轮提示。可选配置在访问目标 Pane/Window 时确认，不应在用户切到不相关 Window 时清除未读状态。
- 不允许为保持状态而无限重复发送 OSC。

### 5.7 tmux 状态栏显示

示意：

```text
[ai]  0:codex 🟠  1:agy ✅  2:agy 🟠  3:zsh*
```

要求：

- 保持现有 Window 名称、编号、活动标记、快捷键和其他插件功能。
- 以 Pane 状态聚合到对应 Window，而不是读取整个 Session 的最后一次事件。
- 对多个 Pane 仍能正确显示优先级或计数。
- 通过用户显式启用或可恢复的管理配置，扩展 `window-status-format` 和当前窗口格式。
- 不能覆盖用户自定义 `status-right`，尤其不能破坏 tmux-continuum 的定时自动保存机制。
- 支持不启用状态栏装饰，仍正常接收 iTerm2 通知。

---

## 6. Provider 适配器规范

Provider 只负责将各工具的生命周期事件映射为统一状态事件，不直接操作 iTerm2 或 tmux TTY。

### 6.1 Antigravity CLI（第一版）

使用当前已验证的原生 Hook：

| 事件 | 转换逻辑 |
|---|---|
| SessionStart | 初始化 idle |
| PreInvocation | 工作中；重复模型调用不产生新轮次 |
| Stop，正常原因且 fullyIdle=true | done |
| Stop，fullyIdle=false | background/working；不得提前完成 |
| Stop，ERROR 或执行限制触发 | error |
| Stop，用户取消且 fullyIdle=true | idle |
| 子 Agent 事件 | 不覆盖根 Agent 状态 |

兼容约束：

- 保留现有 `rootConversationId` / `conversationId` 检查。
- Hook stdin 为 JSON，stdout 只能输出 AGY 要求的合法 JSON；诊断写独立日志或 stderr，不能用 stdout 输出终端状态。
- 保持 Stop Hook 的正常退出决策，不阻止 AGY 完成任务。
- 支持用户已有原生通知；插件首次测试时可用 `AGY_CLI_OSC7501=off agy` 隔离验证，不能一概强制修改全局环境。
- 已修改过全局 Hook 的用户需可安全迁移、回退，不能两套逻辑同时向同一个 Pane 上报。

### 6.2 其他 Provider（后续阶段）

- Codex CLI
- Claude Code
- Gemini CLI
- 其他具有明确生命周期、通知机制的终端 AI 工具

分别阅读其实际安装版本对应官方文档，确认开始、结束、授权等待、异常处理及 Hook 输出契约；不得把 AGY 的 Hook 名称或 payload 直接套用到其他 Provider。新增 Provider 只增加适配器、安装入口和对应测试，不重复核心状态机、tmux 路由及 OSC 实现。

---

## 7. CLI、安装与配置设计

以下为期望实现的接口示例，尚未实现，命令命名可在项目中统一。

```bash
tmux-ai-status doctor
tmux-ai-status status --session ai
tmux-ai-status status --pane %8
tmux-ai-status test --pane %8
tmux-ai-status sync
tmux-ai-status ack --pane %8
tmux-ai-status clear --pane %8
tmux-ai-status install --provider antigravity
tmux-ai-status uninstall --provider antigravity
```

CLI 应支持结构化 JSON 状态输出，便于终端面板或未来 GUI 集成。

期望支持 TPM 安装（正式发布 GitHub 后）：

```tmux
set -g @plugin 'YOUR_GITHUB_USERNAME/tmux-ai-status'
set -g @ai-status-providers 'antigravity'
set -g @ai-status-terminal 'iterm2'
set -g @ai-status-route 'auto'
set -g @ai-status-window-indicators 'on'
set -g @ai-status-notify 'done waiting error'
```

上面的 GitHub 地址、配置项和命令均为拟定接口，不是当前可执行的已发布功能。

安装策略：
1. TPM 负责通用 tmux 插件的分发。
2. AI Provider 专用入口负责其 Hook 注册；AGY 保留原生插件安装支持。
3. 安装过程需可重复执行，检测依赖、版本、冲突和已有配置。
4. 默认不自动开启全局 `allow-passthrough all`。如果某条路由需要该能力，给予明确范围和安全说明，并由用户显式启用。
5. 安装程序可以检查 iTerm2 通知、状态显示 prerequisites，但不擅自覆盖整个 iTerm2 配置；macOS 通知权限由用户授权。
6. 不将用户名、路径、登录状态、私有 Session 快照或原始偏好设置提交 GitHub。
7. 卸载按插件身份精确移除 Hook、相关用户选项、状态记录或管理配置；保留其他插件、数据和用户设置。

---

## 8. 开发实施阶段

### Phase 0：现状审查与真实环境技术验证（阻塞项，已完成）

- [x] 阅读现有项目 README、目录结构和实际实现（仓库当前无 `AGENTS.md`）。
- [x] 标记已有 AGY 状态映射、OSC 透传及迁移测试（`tests/test_status.py`）为回归测试基线，并新增隔离 tmux 3.6a 路由验证套件（`tests/test_phase0_tmux_routing.py`）。
- [x] 完成普通 tmux 同一 Session 内后台 Window 的 `allow-passthrough all` 测试（隔离 PTY 与真实 iTerm2 3.7.10 均通过）。
- [x] 验证 OSC 7501 不同 ID 并存、各自完成和清除（含 `done` 不被另一任务 `working` 覆盖及命名空间前缀清除）。
- [x] 进行两个不同 tmux Session / iTerm2 Tab 的隔离测试（双 Session PTY 与多 Tab AppleScript 只读校验零污染）。
- [x] 验证显式 Client TTY 路由候选，以及无 Client、Control Mode（`-CC`）、嵌套 tmux、不同 socket 等拒绝路径。
- [x] 选择默认路由（路线 B）及可用的后备路由（路线 C / 显式路线 A），形成技术决策记录：[docs/adr/0001-routing-and-state-architecture.md](../adr/0001-routing-and-state-architecture.md)。

**出口条件：**有真实测试结果而不是推测；明确隐藏 Pane 的状态如何可靠到达对应外层 Client。如果无法验证实机，先完成可测试模块，标注尚未通过集成验收，不得宣称 bug 已修复。

### Phase 1：通用核心重构（P0，已完成）

- [x] 项目名称调整为 `tmux-ai-status`（新增 `pyproject.toml` 与 `src/tmux_ai_status/` 包），保留旧版身份与迁移能力。
- [x] 抽取 Provider 基类（`providers/base.py`）、统一事件模型（`models.py`）和纯状态机（`core/state_machine.py`）。
- [x] 实现 Pane 级状态存储（`core/state_store.py`，`@ai_status_record` / `@ai_status`）、Server 实例隔离和每 Server 文件锁并发保护。
- [x] 抽取 OSC 7501 编码驱动（`terminals/osc7501.py`），增加独立 ID（`tmux-ai-status/s<pid>-<start>/pane-<num>`）、Base64 UTF-8 `title` 与作用域 `clear`。
- [x] 实现通过 Phase 0 验证的后台状态路由（`core/router.py`：默认路线 B 显式 Client TTY，受限路线 C 可见 Pane DCS 后备，显式路线 A）。
- [x] 将 AGY Provider（`providers/antigravity.py`）迁入统一架构，将 `scripts/status.py` 接入统一核心并完整保留全部 6 项回归测试。
- [x] 加入诊断信息与 CLI（`core/service.py`、`cli.py`），区分 `stored`、`changed`、`route`、`targets`、`sent`、`skipped`、`failed` 结果。

**出口条件：**两个以上不同 Window/Panes 并行时互不覆盖，后台任务完成可见，其他 Session 不受污染。

### Phase 2：状态生命周期与可视化（P1，已完成）

- [x] 实现 Window / Session 聚合（`core/aggregator.py`：优先级等待 > 错误 > 未读完成 > 工作中 > 已读/空闲，支持多 Pane 计数）。
- [x] 切换 Session、Client 重新附加时同步和差量清理（`core/client_sync.py` + `tmux/hooks.py`：每 Client 投递缓存与差量下发，避免无变化重放刷屏）。
- [x] Pane 关闭、异常退出的清理和 UNKNOWN 状态处理（`remain-on-exit` 触发 `pane-died` 标记 `UNKNOWN` 并清 OSC；`pane-exited`/`after-kill-pane` 触发死 Pane GC）。
- [x] 实现显式确认、重复通知控制（`ack --pane|--window|--session` 清除未读并使 iTerm2 回落 `idle`，同时保留 tmux 诊断记录；每 Client 缓存防重）。
- [x] 实现可选 tmux Window 指示器（`tmux/status_line.py`：基于 `@ai_window_status` 零轮询渲染，不触碰 `status-right`，可精确卸载恢复）。
- [x] 完善 `doctor`、`status --summary`、`sync`、`ack`、`clear`、`gc`、`hooks`、`indicators` 等 CLI 命令。

**出口条件：**切换、断开、重连、关闭 Pane 后不会留下永久 Working 或错误的其他任务状态。

### Phase 3：分发与迁移（P1，已完成本地打包与验证；待用户确认后发布 GitHub）

- [x] 打包通用 TPM 插件（`tmux-ai-status.tmux`）与独立 AGY Provider 原生插件（`providers/antigravity/` + `scripts/build_provider_bundle.py`）。
- [x] 根目录插件与独立 AGY 发布包均通过 `agy plugin validate --strict`。
- [x] 在干净环境验证安装、重复安装、卸载、TPM 重载与独立包脱离仓库运行（`tests/test_phase3_distribution.py`、`scripts/install.sh`、`scripts/uninstall.sh`、`scripts/doctor.sh`）。
- [x] 编写中英文 README（`README.md`、`README.zh-CN.md`）、`CHANGELOG.md`、迁移手册（`docs/migration.md`）及真实兼容矩阵。
- [x] 同机安装旧独立 Hook 与新 Provider 时自动检测并跳过重复发送，在 `doctor` / `install` 中清晰提示迁移命令。
- [ ] 仅在用户确认仓库名、可见性、许可后发布 GitHub。

**出口条件：**已有 AGY 用户不需要重做完整配置；新电脑在满足已文档化的依赖和终端授权时，可通过标准插件安装入口快速启用。

### Phase 4：扩展更多 AI Provider（P2）

- [ ] 逐个验证 Codex CLI、Claude Code、Gemini CLI 的官方事件能力。
- [ ] 每个 Provider 均提供单独的事件解析测试、真实任务验证和安装/卸载路径。
- [ ] 对没有可靠事件接口的工具，明确不支持的状态，避免误判。
- [ ] 根据用户需求考虑额外终端、远程环境及 GUI。

---

## 9. 测试与验收标准

所有 P0 用例通过后才能宣布核心缺陷修复。测试要区分单元测试、模拟集成和真实 Mac + iTerm2 集成；不能用模拟成功代替实际用户场景。

| ID | 场景 | 操作 | 预期结果 |
|---|---|---|---|
| T01 | 原有单任务 | AGY 开始和正常结束 | 工作中 -> 完成，正常通知 |
| T02 | 隐藏 Window 完成 | Window 1 开始，切至 Window 2，等待结束 | 仍收到正确后台完成状态；无需切回 |
| T03 | 多 Window 并行 | Window 1、2 同时工作，1 先结束 | 1 为 Done、2 仍 Working；状态 ID 独立 |
| T04 | 同一 Window 多 Pane | 两个分屏同时运行 AI | 分别记录、汇总正确 |
| T05 | 不同 Session / Tab | 在两个 Tab 各连接不同 Session 并运行任务 | A 的状态不污染 B |
| T06 | 切换整个 Session | Client 从 A 切到 B 再切回 A | 清除旧视图、重建正确关联状态 |
| T07 | 无 Client 时完成 | detach 后任务结束，随后 attach | 存储记录正确；重连能同步，不承诺 detach 时 iTerm2 必然通知 |
| T08 | 重复事件 | 同一轮产生多个 PreInvocation、重复 Stop | 状态稳定，避免同一轮重复通知 |
| T09 | 子 Agent 结束 | 根 Agent 工作中，子 Agent Stop | 根状态不误报完成 |
| T10 | 后台工作未结束 | AGY Stop 且 fullyIdle=false | 不报 Done；保持工作/后台状态 |
| T11 | 错误与取消 | 触发异常、执行限制或用户取消 | 对应 error/idle；不报成功 |
| T12 | Pane 被杀死 | 工作中关闭 Pane/Window | 其记录清理；其他任务保留 |
| T13 | Server 重启 | 重启 tmux 或恢复旧布局 | 不恢复假的 WORKING；旧任务标识不冲突 |
| T14 | 非法 tty / socket | 缺省或伪造 TMUX/PANE，目标不是合法用户 TTY | 拒绝发送、保留诊断、不阻断 AI |
| T15 | 终端传输失败 | 模拟 write 超时/错误 | 状态仍可在 tmux 查询；日志准确 |
| T16 | 旧版迁移 | 旧 Hook 已启用，再安装新插件 | 不重复报告；可精确回退 |
| T17 | 新机器安装 | 干净配置、有效依赖 | 一次安装完成；无硬编码本机路径 |
| T18 | 现有 tmux 配置 | 保留快捷键、标题及续存插件 | 原功能全部正常；无覆盖用户配置 |
| T19 | 状态重放 | 同一 Client 切换 / 重新连接 | 不持续刷屏，不重复重放无变化状态 |
| T20 | 日志隐私 | 检查日志、异常输入 | 不包含提示词、对话、凭据和原始工具输出 |

建议增加下列自动化测试模块：

- 状态转换表、重复及乱序事件。
- OSC 7501 ID 编码、合法字符、title 编码和精确 clear。
- 私有状态存储、锁竞争、多个 Server 隔离。
- Client 路由过滤、多 session/linked window、control mode 拒绝。
- Provider Hook 的 stdin/stdout、异常 fail-open、根/子 Agent。
- 安装、升级、迁移、回滚、卸载幂等。
- tmux 集成测试应使用单独 Server socket，禁止在开发者正在工作的默认 tmux Server 上执行 kill-server 或破坏性用例。

---

## 10. 交付与维护要求

每个 Phase 完成时提交：

1. 改动说明与测试结果。
2. 尚未验证的真实终端场景及风险。
3. 配置变更、安装/回退说明。
4. 更新 README、CHANGELOG 及状态/路由设计文档。
5. 提供可复现的本地测试命令；不要宣称 GitHub 已发布或全部 Provider 已支持，除非实际完成。

建议新通用项目首个可用版本暂定 `v0.1.0`，现有 AGY 专用 `v1.0.0` 作为迁移来源。若项目已有版本策略，按其实际发布记录调整。

### 验收总判定

- 原生 AGY 状态同步回归测试全部通过。
- 后台 Window 完成、独立 Pane 状态、跨 Session 隔离 P0 用例通过。
- 状态存储与通知投递职责分离。
- 现有 tmux 使用方式无需改变，已有插件和快捷键不被破坏。
- 新用户可以使用正式的插件分发入口安装，而不需要理解或手工编写 Hook 和绝对路径。
- 不支持或未验证的条件在 README 中有准确说明。

---

## 11. 提供给实现 Agent 的执行指令

> 请根据本计划审查当前项目，先完成 Phase 0 的技术验证及 Phase 1 的通用核心重构。优先修复后台 Window 任务完成后 iTerm2 状态无法更新，以及不同 Pane 多 AI 任务互相覆盖的两个缺陷。
>
> 必须保留当前已成功的 AGY 适配器行为，不允许直接覆盖或破坏用户已有的 tmux、TPM、tmux-resurrect、tmux-continuum、AGY Hook 或 iTerm2 设置。通过清晰的接口完成 Provider 与状态核心、tmux 路由、终端输出的解耦。
>
> 从现有源码和实际版本出发，先提供现状审查、技术决策及任务清单，再逐步修改、测试、记录结果。不得未经真实环境验证便承诺后台路由有效，不得因当前只支持 AGY 而将整个项目命名为 AGY 专用工具，也不得以支持其他 Provider 为由推迟 P0 缺陷修复。

---

## 12. 技术参考

- [tmux 官方源码与手册](https://github.com/tmux/tmux/blob/master/tmux.1)
- [tmux 官方选项定义：allow-passthrough](https://github.com/tmux/tmux/blob/master/options-table.c)
- [iTerm2 Session Status](https://iterm2.com/3.7/documentation-session-status.html)
- [iTerm2 Proprietary Escape Codes / OSC 7501](https://iterm2.com/3.7/documentation-escape-codes.html)
- [Google Antigravity CLI Hooks](https://antigravity.google/docs/hooks/?tab=cli)
- [Google Antigravity 原生插件开发](https://antigravity.google/docs/build-plugins/)
- [TPM 命令行插件管理](https://github.com/tmux-plugins/tpm/blob/master/docs/managing_plugins_via_cmd_line.md)

注意：链接的官方文档可能不断更新，开发时应以实际安装版本为准，并对关键命令进行验证。
