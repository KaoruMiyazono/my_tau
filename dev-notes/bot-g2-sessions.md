# G2：事件驱动的 append-only JSONL 会话历史

本文记录 G2 完成时的边界；后续队列、持久去重和请求故障隔离见 [G3 实现记录](bot-g3-worker.md)。当前整体进度以 [执行计划](bot-vibe-coding-plan.md) 为准。

## 状态与目标

G2 已实现并通过离线验证：持久化已完成消息、恢复会话、隔离聊天、切换到新会话，以及处理取消和写入失败。不连接 Telegram，不实现消息队列、自动压缩或长期事实记忆。

这里的“记忆”是可恢复的会话历史，不是自动提取用户事实。没有新数据库依赖，也没有修改 `tau_agent`、`tau_ai` 或 `tau_coding`。

## 结构与职责

- `tau_personal.runtime.agent.PersonalAgent.load(...)`：显式选择持久化模式；原构造函数仍支持纯内存模式。Provider 依旧由调用方创建和关闭。
- `tau_personal.persistence.session.SessionJournal`：内部持久化接线、稳定 entry ID、失败重试、恢复校验和末尾工具修复。
- `tau_personal.runtime.conversations.PersonalSessionStore`：管理“渠道无关的聊天标识 → 当前 session”映射，复用现有 Agent 对象，提供 `open()` 与 `new()`。

```text
PersonalSessionStore.open(key)
       │ 读取 routes.jsonl
       ▼
PersonalAgent.load(config, provider, storage)
       ├─ 校验配置与历史，恢复 SessionState
       ├─ 只追加缺失的末尾工具中断结果
       ├─ Harness.replace_messages(恢复的消息)
       └─ Harness.subscribe(SessionJournal.on_event)  ← 先注册

应用/前端随后 subscribe(listener)
       │
run(text) → prepare / flush → 上下文检查 → Harness
       │
       └─ message_end → 持久化 → 后续订阅者
                    取消时的 notify-only 修复也会经过这里
```

不将存储绑在前端消费循环上。文本 delta、工具进度和展示状态不作为已完成消息追加；没有收到 `message_end` 的半截助手输出不伪装成完整回复。

## 数据目录与格式

默认根目录独立于 Tau 原有数据：

```text
~/.tau-personal/
  routes.jsonl             # 标准 CustomEntry，记录映射变化
  sessions/
    <随机 UUID>.jsonl      # SessionInfoEntry、版本标记、ModelChangeEntry、MessageEntry
```

- 可以显式传入不同的根目录，普通测试和示例使用临时目录。
- 聊天标识只保存在记录正文，不用作文件路径；route 中的 session ID 必须是规范 UUID，不能跨聊天共享。
- 使用 Tau 原有 SessionEntry 编解码、SessionState 和 JsonlSessionStorage，不自创消息 JSON 格式。
- 新建目录使用 owner-only 权限；JSONL 的原子临时文件和锁文件也限制其他用户访问。不会擅自 chmod 调用者已有的数据根目录。
- 不自动读取 `~/.tau/sessions/`、凭证、插件或 Skills。数据根目录仍应是可信的本地私有目录，而不是不可信共享目录。

### append-only 的准确含义

历史记录逻辑上只追加，已提交记录及其前缀字节不修改、不删除；`new()` 也不删除旧文件。

每次提交调用 Tau 的 `append_batch()`，包括单条消息。现有 JSONL 实现采用同目录临时文件、fsync、替换和目录 fsync，所以是**逻辑 append-only，不是只使用文件 append 系统调用**。这样可以复用已有原子批次语义，降低半行写入风险；代价是每次批次要复制已有文件，暂不作为大规模历史数据库使用。

损坏的半行或无效记录会导致明确失败，不自动截断、跳过或改写原文件。即使末尾是一条完整 JSON，缺少结束换行也拒绝继续：Tau 的 batch 直接连接字节，不能让下一条记录与它粘连。此校验同时用于会话和路由日志。

## 失败与恢复语义

### 1. 稳定 ID 与有序重试

`message_end` 到达时先复制消息快照，创建一个稳定的 MessageEntry，并保留在待提交列表。重试不重新生成 entry ID。

每次 flush：

1. 读取并核对已知历史前缀，发现外部改动就拒绝继续。
2. 比较磁盘额外记录与待提交记录的精确前缀。
3. 对已写入但返回错误的相同记录，只确认已有 ID，不重复追加。
4. 对剩余待提交项进行原子 batch 写入。

首次写入错误仍向调用方抛出 `SessionPersistenceError`，即使 finally 中的 reconcile 随后成功，也不把原请求当作正常完成或自动重跑。

### 2. 取消不能丢修复，也不能掩盖存储故障

延续 G1：先设置 Harness 取消 token，再取消其运行任务，并等待清理结束。

Harness 清理时会向订阅者推送未结工具的中断结果。Journal 接住这些 notify-only 事件；运行退出前再次尝试 flush。若仍失败：

- 原本的取消继续抛出 `CancelledError`，不被存储错误替换。
- `agent.persistence_error` 保留最近一次存储错误。
- 下一次输入先尝试完成旧写入；故障未解决就不调用 Provider，也不接纳新的用户消息到历史。

有一个边界情况：真实工具结果已经写入，但循环尚未将其加入内存就被取消，Harness 可能生成额外的中断修复。Journal 在同一次模型工具批次内保留原结果，不再保存冲突的第二个结果。最终内存状态从已提交历史重建；这类实时修复事件不应被展示端误当成另一次工具执行。

### 3. 重启不重跑历史工具

加载只重建消息，不调用模型或工具。

若历史仅在末尾缺少工具结果，使用 Tau 的 `repair_tool_history()` 计算缺失结果，并追加“工具中断”结果。不会重放旧 `bash/write/edit`。结果缺失也不代表外部效果没有发生，不能因此自动重试副作用。

若修复需要插入到历史中间、丢弃孤立结果或重排已有消息，G2 拒绝加载，保留现场；没有复制 CodingSession 的完整分支修复体系。

以下情况同样拒绝：损坏 JSON、重复 entry ID、断开的父链、非线性历史、未知版本、工作目录不匹配、route 身份不匹配。显式选择的新模型会追加 ModelChangeEntry，不偷偷恢复或切换 Provider 配置。

## 会话路由与新会话

`open(key, config=..., provider=...)` 读取当前映射，无映射时才创建会话；重启后使用新的 Store 实例即可恢复。已映射文件丢失或为空时不自动创建同名空记录。

`new(...)` 先提交新会话元数据，再追加映射记录。旧历史始终保留：

- 当前 Agent 正在运行时拒绝切换；调用方先取消并 await 原运行。
- 发布映射失败，可能留下未引用的候选文件；不自动删除，也不重跑模型。
- 若映射已经写入后才报错，再调用 `open()` 读取磁盘上的实际映射，而不是猜测仍然指向旧会话。
- 元数据与路由不是跨文件原子事务，不承诺 exactly-once，也没有后台 orphan 清理。

**一个数据根目录只使用一个 Store、一个应用进程。**Store 的锁保护本进程映射操作，缓存保证同一聊天返回同一个 Agent。文件锁不是多进程对话锁，前缀检查也不是跨进程 compare-and-swap。`new()` 不撤销调用方持有的旧 Agent 引用，应用后续必须通过当前映射路由输入。

Store 不是鉴权层；调用方必须先验证 Telegram user ID 和私聊 chat ID，再访问它。Telegram 命令 `/new` 的适配留在 G4。

## 显式上下文限制

新增 `PersonalAgentConfig.max_context_chars`，默认 200,000：

- 按活动 AgentMessage 的 JSON 序列化字符数计量，首次模型调用前还包括拟接纳的新消息。
- 在 `finish_turn` 回调再次检查，避免工具输出超限后继续请求下一次模型。
- 超限抛出 `ContextLimitError`，提示新建会话，不静默裁剪或删除历史。
- 已完成的大回复/工具结果仍保存；即使它导致回合结束时超限，也不会丢弃。调用方需要处理超限提示，而不是假定保存了回复就一定收到 `agent_end`。

这是应用级消息体量保护，不是模型 token 计数；不包含 system prompt 和工具 schema，不保证适配任意 Provider 的上下文窗口。自动压缩和模型预算留待后续实现。

## API 示例（离线）

```python
from pathlib import Path

from tau_agent.messages import AssistantMessage
from tau_agent.provider_events import AssistantDoneEvent
from tau_ai import FakeProvider
from tau_personal import PersonalAgentConfig, PersonalSessionStore


async def demo(private_data_root: Path, workspace: Path) -> None:
    config = PersonalAgentConfig(model="fake", cwd=workspace)
    provider = FakeProvider([
        [AssistantDoneEvent(reason="stop", message=AssistantMessage(content="先读 Harness。"))]
    ])
    store = PersonalSessionStore(private_data_root)
    agent = await store.open("demo:learning", config=config, provider=provider)
    await agent.run("如何学习 Tau？")

    restarted_provider = FakeProvider([])
    restarted = PersonalSessionStore(private_data_root)
    restored = await restarted.open("demo:learning", config=config, provider=restarted_provider)
    assert restored.messages == agent.messages
    assert not restarted_provider.calls

    fresh = await restarted.new("demo:learning", config=config, provider=restarted_provider)
    assert fresh.session_id != restored.session_id
    assert not fresh.messages
```

`private_data_root` 应为专用测试目录；不能同时让两个 Store 对同一会话运行。示例中的旧 Store 仅用于展示对象重建，后半段不再向它提交输入。真实 Provider 的关闭由未来应用入口负责。

## 验证与已知限制

```bash
uv run pytest tests/test_personal_agent.py tests/test_personal_sessions.py tests/test_agent_harness.py tests/test_agent_loop.py tests/test_agent_turns.py tests/test_coding_tools.py tests/test_session.py tests/test_tool_history.py tests/test_coding_session.py tests/test_package_metadata.py
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run tau --version
git diff --check
```

实际结果：

- G2 前的 PersonalAgent、session、tool-history 基线 74 项通过。
- G2 新增 42 项通过；上述回归集合共 392 项通过。
- Ruff、格式、mypy、原 CLI 版本和 diff 空白检查通过；wheel 测试验证新模块确实打包。
- 额外运行两个独立 Python 进程，使用临时目录和 FakeProvider：进程 1 保存两条消息，进程 2 恢复两条，Provider 调用次数为 0。
- 未运行全量 pytest、真实模型或 Telegram 服务；未使用真实凭证、私聊数据，未 commit、push 或发布。

G2 完成时没有消息去重、发送回执、跨重启队列、自动恢复执行或长期事实记忆；不能把这里的存储重试等同于外部工具或 Telegram 的 exactly-once。

G2 之后的 G3 已完成队列、持久去重和故障隔离；G4 已补 Telegram 与保守 outbox，见 [G4 指南](bot-g4-telegram.md)。可恢复执行队列、长期事实记忆和 exactly-once 送达仍未实现。
