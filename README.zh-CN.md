# AGY iTerm2 状态同步插件

适用于 Antigravity CLI + 普通 tmux + iTerm2，将 Agent 工作中、已完成、异常等状态同步到 iTerm2 标签页，无需在新电脑上手动编写 AGY Hook。

## 使用条件

- macOS 与支持「会话状态」的 iTerm2（已验证环境为 3.7.10）。
- 支持转义序列透传的 tmux（已验证环境为 3.6a）。
- 支持原生生命周期 Hook 的 Antigravity CLI（已验证环境为 1.6.4）。
- PATH 中存在 python3（3.8 或更高版本），无需安装第三方依赖。
- 在 tmux 配置中启用 `set -g allow-passthrough on`，并运行 `tmux source-file ~/.tmux.conf` 重载。仅在可信终端工作环境中启用透传。

## 安装

进入解压后的插件目录：

```bash
agy plugin install .
```

未来发布至 GitHub 后，可以使用：

```bash
agy plugin install https://github.com/YOUR_GITHUB_USERNAME/agy-iterm-status
```

上面的 GitHub 地址只是示例，仓库当前尚未发布。

### 已安装旧版独立 Hook 的电脑

插件在识别到旧版全局 Hook 仍启用时不会重复发送。先安装本插件，再执行：

```bash
python3 scripts/status.py --disable-legacy
```

这只会备份并停用原有的 `iterm2-tmux-status` Hook，不会删除旧脚本或修改其他组。等当前任务结束后重启 AGY。若需回退，请先禁用插件，再使用 `python3 scripts/status.py --enable-legacy` 恢复旧版。

## 测试

在一个可见的 tmux Pane 中：

```bash
python3 scripts/status.py --doctor
python3 scripts/status.py --test
AGY_CLI_OSC7501=off agy
```

最后一条命令暂时关闭 AGY 原生的 OSC 7501 输出，便于验证插件自身的状态同步。

进入 AGY 后输入 `/hooks`，应显示 SessionStart、PreInvocation 和 Stop 三个 Hook。实际提交一个任务，观察标签页状态。诊断日志路径：

```bash
tail -n 30 ~/.gemini/config/agy-iterm-status-plugin.log
```

在 iTerm2「显示 → 工具箱 → 会话状态」中开启「在标签页上显示状态」，按需对 done/error 设置通知，并在 macOS 系统通知中允许 iTerm2 发出通知。

## 状态和限制

- 工作中：PreInvocation。
- 已完成：正常 Stop 且 fullyIdle 为 true，表示当前轮次已结束，可查看结果，不代表已验证任务结果正确。
- 异常：系统错误或执行限制触发。
- 后台任务未结束：保持工作中，避免提前报完成。
- 用户取消且无后台任务：空闲。
- 子 Agent 事件及非 tmux 会话：忽略。
- 等待授权或回答问题仍使用 AGY 自身通知，本插件不根据工具调用猜测等待状态。
- tmux Pane 不可见或已断开时，iTerm2 可能无法收到透传。
- 不会收集提示词、对话内容或工具输出。本插件仅记录状态、Pane 和诊断结果。
- 不会自动修改 tmux、iTerm2、macOS 通知权限或安装其他软件。

## 开发

```bash
python3 -m unittest discover -s tests -v
agy plugin validate --strict .
```
