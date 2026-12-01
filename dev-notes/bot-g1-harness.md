# G1：事件驱动的 Personal Agent 核心

本文记录 G1 完成时的边界；后续已完成的持久化与恢复见 [G2 实现记录](bot-g2-sessions.md)，当前整体状态以 [执行计划](bot-vibe-coding-plan.md) 为准。

## G1 完成时能做什么

`tau_personal.PersonalAgent` 直接组合 `AgentHarness`，使用一个显式传入的 Provider、model 和工作目录，消费模型/工具循环，并通过订阅者分发原有 Tau 事件。

这个切片是离线可验证的运行核心，不是已经能连接 Telegram 的 Bot。未实现身份验证、消息收发、会话文件、重启恢复、排队、自动压缩或长期记忆。

用户已选择 Telegram，并将最初的低风险工具方案改为 Tau 的 `read/write/edit/bash` 四工具，首个任务是随时阅读、理解 Tau。完整决策见 [执行计划 G0](bot-vibe-coding-plan.md)。

## 调用链与模块 owner

```text
fake 渠道 / 未来 Telegram 应用入口
       │ run(text)
       ▼
tau_personal.PersonalAgent
       │ 为单次运行创建并拥有 drain task
       ▼
tau_agent.AgentHarness
       ├─ tau_ai Provider
       ├─ tau_coding.tools 四工具工厂
       └─ subscribe(listener)
               ├─ G2：持久化订阅者（尚未实现，未来先注册）
               └─ fake 渠道 / G4：Telegram 展示订阅者
```

- `run()` 负责把流消费到底，不返回“最终回复成功”的布尔值。正常结束也可能包含 `stop_reason="error"` 的助手消息。
- `subscribe()` 复用 Harness 的同步/异步 listener 契约与取消订阅能力，不另建事件总线。
- 渠道读取 `MessageEndEvent` 等 provider-neutral 事件，不依赖模型厂商原始数据。
- `cancel()` 先设置 Harness 的协作取消 token，再取消 drain task；`run()` 等待清理结束，才释放运行状态。
- 即使外层调用者取消或超时，也先由应用 owner 接住取消，再中断 drain，避免漏掉 Harness 的工具中断修复事件。
- 清理期间的重复取消不会再启动第二个运行。取消不意味着工具外部效果被回滚。
- Provider 是借用对象，由创建它的应用入口关闭；核心不猜测对象是否应该关闭，也不加载凭证或创建真实连接。G4 入口需要在退出和启动失败时关闭其拥有的客户端。

## 默认限制与安全边界

- 输入最多 16,000 字符，拒绝空白输入。
- 每次请求最多 20 个模型回合；一个回合可以调用多个工具，不能理解为最多 20 个工具调用。
- 180 秒运行预算，到时发起取消并等待清理；不承诺不合作的任务在 180 秒内必然退出。
- 同会话并发请求明确报错；有界 FIFO 由 G3 实现。
- 工作目录必须显式给出且已存在。工具相对路径在该目录解析，仍可访问目录之外的资源。
- 四工具直接复用 Tau executor，包括参数校验、文件处理和 Shell 取消语义，没有为 Bot 重写一套工具。
- 暂按纯文本场景禁用 `read` 的图像附件输出，避免假定当前模型或未来 Telegram 展示已支持图片。
- 不自动加载 `AGENTS.md`、Skills、Extensions、Tau 配置或历史会话。阅读项目指令的显式信任策略留待后续需求。

system prompt 鼓励阅读优先、基于真实代码解释，仅在用户要求时修改或执行；这不是权限校验或沙箱。真实部署应使用专用运行环境，避免向 Shell 暴露无关凭证。G1 没有远程入口，也不能单独用于安全地接收不可信请求。

## 为什么不直接复用 CodingSession

需要的是 Tau 的模型/工具循环，而不是 coding 应用的项目资源发现、CLI 命令和 TUI 生命周期。这里只复用 `tau_coding.tools` 工厂；检查其导入链后，未发现会自动加载配置、插件或凭证的入口，并用不加载项目资源的回归测试保护边界。

持久化会学习 CodingSession：在 Harness 的 `message_end` 事件上追加标准 SessionEntry 到 JSONL，而不是依赖展示端收到了哪些事件。取消清理也有 notify-only 修复，存储订阅者必须接住它们。失败重试、稳定 entry ID、部分写入与恢复将在 G2 单独测试，不在 G1 假装具备。

JSONL 保存的是会话历史；没有自动把摘要、工具输出或用户聊天写成长期个人事实。

## Telegram 与 Akashic 调研状态

- 官方入口：[Bot API](https://core.telegram.org/bots/api)、[Bot FAQ](https://core.telegram.org/bots/faq)。计划采用 long polling，G4 前核对更新确认、重复投递、发送与错误处理协议。
- 本轮两次请求 Telegram 官方 API 文档均超时，未取得页面内容；不据此声称已核实具体 API 字段或限制。本切片没有依赖未验证的 Telegram API 实现。
- 阅读本地 Akashic 的渠道契约，只借鉴“渠道展示事件与模型执行解耦”的原则。Tau 已有类型化事件足够支持当前切片，不复制它的 Channel runtime、ServiceKey、Fiber/Effect 或插件协议。

## 如何验证

```bash
uv sync --dev --locked
uv run pytest tests/test_personal_agent.py tests/test_agent_harness.py tests/test_coding_tools.py tests/test_package_metadata.py
uv run ruff check src/tau_personal tests/test_personal_agent.py tests/test_package_metadata.py
uv run ruff format --check src/tau_personal tests/test_personal_agent.py tests/test_package_metadata.py
uv run mypy
uv run tau --version
```

测试中的 Provider 和渠道均为 fake。四工具只操作 pytest 临时目录，Shell 仅执行固定的无害命令，不使用真实 Telegram、模型账号或网络。

覆盖：输入到最终回复事件、取消订阅、真实四工具链、无效参数、Provider 错误、轮数预算、无效配置、无隐式资源加载、重叠运行拒绝、取消、超时、重复取消与工具修复事件。wheel 测试同时验证新包及 `py.typed` 确实被打包。

本轮实际验证结果：

- 实现前：Harness、四工具与打包基线共 47 项通过；新增测试在包不存在时按预期因导入失败。
- 实现后：`test_personal_agent.py` 新增 21 项通过；连同 Harness、Agent loop、turn、四工具和打包测试，共 111 项通过。
- 全仓 `ruff check .`、`ruff format --check .`、`mypy` 与 `git diff --check` 通过。
- `uv run tau --version` 输出 `tau 0.4.12`，原入口仍可用。
- 未运行全量 pytest、真实 Telegram 或真实 Provider smoke test；未 commit、push 或发布。

## 下一步

G1 完成后的 G2/G3 已逐步落地。G1 阶段没有 Bot CLI；后续 G4 已实现 Telegram 入口并完成离线验证，配置与启动见 [G4 指南](bot-g4-telegram.md)，真实账号联调仍待用户执行。
