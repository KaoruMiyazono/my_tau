# `/compact` 无安全切点：离线复现与回归

> 本文是 `caa8dc1` 的历史复现记录。后续[异常历史压缩 B 段](bot-exception-aware-compaction.md)已修复早期异常永久阻塞，关联 characterization 已按新政策更新；本页旧结果不再代表最新运行行为。

## 1. 本次范围

用户提供的反馈是：

```text
未压缩：没有可摘要的完整旧轮次；近期/未完成内容必须保留。
阶段（最近可确认）：上下文摘要/发布；类别：原因未知；HTTP：未报告/不可确认。
```

本次只做离线复现与回归，不修改压缩策略或诊断 UI，不读取真实会话/配置，不启动、停止或重启真实 Bot，不发真实模型或 Telegram 请求。没有用用户的真实请求编号制作 fixture。

基线为 `8fc65a5`。工作区已有 `channels/telegram/app.py` 与 `runtime/worker.py` 的中文注释/方法 docstring 改动；已审阅但保留，不纳入本次提交。原未跟踪 D1 学习笔记也不修改、不提交。

## 2. 真实调用链

```text
Telegram /compact
  → Worker 的 compact 任务
  → PersonalAgent.compact() / _compact()
  → 从最近的原始 UserMessage 边界向前试选
  → Journal.plan_compaction() / projection.plan_compaction()
      → 切点之前必须有新的原始消息，不能只重复摘要旧摘要
      → 工具调用/结果必须完整配对，不能切开工具批次
      → 每个被覆盖的原始用户轮次必须正常结束
  → 无可用计划：CompactionRejected("no_boundary")
      → Worker 返回 COMPACTION_REJECTED
      → Telegram 投递固定拒绝原因与通用诊断
```

“正常结束”的当前检查：轮次以 UserMessage 开始，以非空、无 tool calls、`stop_reason="stop"` 的 AssistantMessage 结束，且轮次内部没有 `error` / `aborted` 助手消息。只配齐工具结果但缺少最终助手回答，也不是可覆盖的完整轮次。

这里的选择是**连续旧前缀 → 摘要 + 保留后缀**，不是从日志中任意挑出几个成功轮次。因此异常轮次可能挡住其后的正常轮次；不能简单跳过异常消息后把后续内容单独塞进现有检查点。

## 3. 实际复现结果

新增 [`tests/test_personal_compaction_boundaries.py`](../tests/test_personal_compaction_boundaries.py)，使用临时 JSONL、真实 Journal/Agent/Worker/Telegram 应用与 FakeProvider/FakeTelegram。额外禁止 DNS/TCP 连接，防止意外访问真实网络。

| 合成历史 | 当前结果 | 摘要模型调用 |
| --- | --- | --- |
| 空历史 | `no_boundary` | 0 |
| 只有一个完整用户轮次，即使正文很长 | 必须保留最近轮次，拒绝 | 0 |
| 第一轮 error / aborted / length / 空的 stop，后有正常轮次 | 旧前缀不能覆盖，拒绝 | 0 |
| 最早用户问题没有回答，后有正常轮次 | 拒绝 | 0 |
| 旧工具调用/结果已配对，但缺最终助手回答 | 拒绝 | 0 |
| 两个正常完整轮次，窗口未知 | 摘要较早一轮、保留最近一轮；重开采用同一投影 | 1 |
| 正常旧轮 → 异常轮 → 正常新轮 | 可先摘要异常轮之前的正常旧前缀；异常及后续逐条保留 | 1 |
| 上一行压缩完成后再压缩 | 被异常轮次挡住，不能只重压旧摘要 | 不增加 |
| 工具结果 `is_error=True`，但模型随后正常解释/结束 | 允许覆盖该完整轮，错误结果会进入摘要材料 | 1 |
| 旧轮正常、最近轮只有未回答的用户问题 | 可摘要旧轮，原样保留未完成最近轮 | 1 |
| 最早轮失败，再新增三个正常轮次并重开 | 仍然拒绝，不会因多聊天/重启自动解除 | 0 |

失败工具结果与失败助手结束不是一回事：`ToolResultMessage.is_error=True` 本身不把整轮永久标为失败；后续正常的最终回答可使该轮满足当前边界条件。

拒绝用例均核对：在已经 prepare 完成、无待恢复写入的合成会话中，Agent session 字节、原始消息、投影、摘要尝试数和检查点数不变；FakeProvider 调用数不增加。平台命令的 request/inbox/outbox 正常持久化不是 Agent session，也不是模型调用。

成功用例核对：模型投影粗估确实缩小；仅一次 `tools=[]` 摘要调用；原始消息保留；旧日志字节仍为新日志前缀；恢复不重复摘要。历史 bash 调用放置了若重放便会生成标记文件的合成命令，结果未生成标记文件。

## 4. 用户看到的那组文案也已复现

使用假 Telegram 先产生一次助手错误，再正常回答下一轮，然后提交 `/compact`，可以得到同样的拒绝、64 位请求编号、`上下文摘要/发布` 阶段、`原因未知` 类别与无 HTTP 状态。

此时两次 Provider 调用都属于先前的普通聊天；**拒绝的 compact 没有发起摘要模型请求，也没有创建摘要尝试或检查点**。因此 HTTP 未报告不是 Telegram 或模型网络又坏了。

`原因未知` 是 Worker 当前给 `CompactionRejected` 统一使用的 `FailureCategory.UNKNOWN`；业务原因实际上已知。阶段只是粗粒度流程标签，不证明已经生成摘要或进入发布。新测试将它标注为当前行为的 characterization，不把这个不准确的分类宣称为理想 UX。

## 5. 能得出与不能得出的结论

能确认：

- 正常的压缩成功路径没有整体失效。
- 能稳定复现“早期失败轮阻止后续前缀压缩”的可用性限制。
- 模型容量未知不是这条 `no_boundary` 拒绝的直接原因。
- 继续聊天或重启不是可靠的解除方法；不要据此循环提交 `/compact`。

不能确认：

- **没有读取用户真实会话，不能断言其实际是哪一轮阻塞。**
- FakeProvider 不证明 GLM 实际摘要质量、真实容量或费用。
- 拒绝时未调用摘要模型，不表示此前普通聊天或工具没有副作用。

临时绕行可由用户自行 `/new` 开启独立会话，旧会话不会因此删除；新会话仍需有可覆盖的完整旧轮，才可能压缩。

若后续授权修复，建议先补“哪类边界失败/是否存在异常前缀”的脱敏计数与准确的预期拒绝分类；如需放宽对失败轮次的限制，应单独设计保留错误/未知副作用证据的投影政策。不能直接删异常记录、把失败改为成功或截断工具链。本轮不实施这些变化。

后续方案见[异常历史可压缩开发设计](bot-failed-span-compaction-plan.md)，状态为待实现；它不改变本页记录的当前行为或测试结果。

## 6. 验证

新增 17 个测试项，包含 8 类拒绝、4 类异常中段与成功/恢复/工具错误恢复/最近轮保留/Telegram 反馈等对照。既有 projection/summary/command 基线 **79 passed**。

最终结果：

- 新增文件单独执行：**17 passed**，包括禁止 DNS/TCP 的额外保护。
- `uv run pytest -q -W error tests/test_personal*.py tests/test_telegram*.py tests/test_openai_model_limits.py tests/test_openai_usage_reporting.py`：**487 passed**。
- `TZ=UTC uv run pytest`：**2734 passed，2 skipped**；跳过项为既有 Windows/PowerShell updater 用例。
- `uv run mypy`：**151 source files**；新增测试 Ruff、格式检查和 `git diff --check` 通过。
- 既有两处用户文件的 SHA-256 与测试前一致；忽略 docstring 后的可执行 AST 与 `HEAD` 一致，本次测试不依赖未提交的新运行策略。

仅新增测试和本说明、更新笔记索引，不修改生产源码。所有数据均为临时 fixture，未读改真实配置、会话或凭证，未启动真实服务。离线回归不能替代用户实际会话根因确认或真实 GLM 摘要验收。
