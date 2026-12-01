# G3：有界队列、故障隔离与持久去重

本文记录 G3 的边界。后续 Telegram 接线和 G4 中发现的关闭唤醒修复见 [G4 指南](bot-g4-telegram.md)；实际进度以执行计划为准。

## 状态

G3 已实现并通过离线验证。新增 `ConversationWorker`，在 G1/G2 之上管理请求生命周期；不修改 Tau 核心，也不连接 Telegram。

核心目标：一次 `flush` 或模型异常只让当前请求失败，不让常驻 worker 悄悄退出；不能安全接纳新请求时，则明确停用并暴露故障，而不是吞掉异常继续执行工具。

## 最小结构

```text
未来 Telegram 适配器（先鉴权）
       │ AgentRequest + RequestIdentity
       ▼
ConversationWorker.submit()
       ├─ RequestLedger：accepted / started / finished
       ├─ 普通请求：最多 8 条等待 + 1 条活动请求
       ├─ cancel 控制：不进入普通队列，绑定当前活动请求
       └─ RequestTicket.wait() → RequestOutcome
                          │
                     PersonalAgent.run()
                          │
                  Harness → 模型 / 四工具
                          └─ G2 message_end → 会话历史
```

- `requests.py`：请求身份、结果类型与内部去重日志。
- `worker.py`：串行执行、取消控制、任务监督、停机与状态事件。
- `PersonalAgent.validate_input()`：复用原输入校验，在提交接纳记录前拒绝无效文本。
- `PersonalSessionStore.request_storage(key)`：提供与 session 切换无关的独立请求日志路径。

仍限定单进程：每个数据根目录一个 Store，每个聊天一个 worker，同一个 Agent 不交给多个 worker 或外部运行入口并发使用。不同聊天的 worker 可以独立运行，但四工具仍可能访问相同宿主资源；这不是文件系统或权限隔离。

## 队列与控制语义

- 默认最多排队 8 条，不包含当前活动请求；FIFO，不混用 steering / follow-up。
- 队满返回 `full`，不写接纳记录、不消耗消息 ID，之后可以用同一 ID 再提交。
- 重复请求先去重，再判断队列是否满，不重复占用队列。
- 取消请求使用 `kind="cancel"`，不携带 prompt 正文，不占等待槽位。
- 取消在同一准入锁内绑定当时的活动请求，再执行取消；重复取消只返回旧结果，不会误取消后面的任务。
- 取消只针对活动请求，不清空等待队列；没有活动请求时返回 `idle`。已排队请求在清理结束后继续。
- `cancel_requested` 表示发出了取消请求，不保证模型或工具尚未完成，也不代表外部副作用被回滚。

这是渠道无关 API，尚未解析 Telegram `/cancel`。`/new` 的平台协调留在 G4：先关闭旧 worker 并等待清理，再调用 G2 的 `new()`，最后用同一个聊天的请求日志创建新 worker。未开始的旧队列请求不能悄悄移到新 session。

## 你提出的 flush 异常如何处理

worker 在每次执行边界分别处理：

| 情况 | 请求结果 | worker 行为 |
| --- | --- | --- |
| 会话持久化失败 | `storage_error` | 继续存活；下一请求仍必须通过 G2 的旧写入 flush，未恢复前不调用模型 |
| 上下文超限 | `context_limit` | 不裁剪历史；等待后续新会话操作 |
| 运行超时 | `timeout` | 等清理结束后处理下一请求 |
| 用户取消 | `cancelled` | 不退出 worker，不自动重跑 |
| 模型错误、截断或没有最终文本 | `model_error` | 不把 `agent_end` 当成功 |
| 单次运行的其他 Exception | `failed` | 保留 `last_request_error`，处理后续请求 |
| 请求日志不可确认、worker 自身异常或外部任务取消 | `failure` 可见，worker 停用 | 拒绝新请求，取消并等待活动运行，给待处理 ticket 明确结果 |

会话写入错误与接纳日志错误必须区别对待。后者意味着无法可靠判断哪些输入已经取得执行资格，继续执行可能重复副作用，因此不能仅转换成一条提示后继续消费队列。

`wait_stopped()` 等待 worker 退出；退出不代表请求成功，调用方应检查 `failure` 或 `failed` 状态事件。后台 task 的异常会被检索并转成可观察故障；不使用无监督的自动重启循环。

普通请求的 ticket 在运行清理与终态记录确认后完成；服务级故障可能先给 ticket 一个保守的 `interrupted/not_run` 结果，这不证明资源已经清理完毕。切换会话或释放 Provider 前仍必须等待 `aclose()` / `wait_stopped()`。

## 去重与持久化边界

去重身份由以下三项共同组成：

```text
平台实例 / 机器人身份 + 聊天标识 + 平台消息 ID
```

`platform` 应包含渠道实例身份，但不要放 Bot Token。G4 需选择稳定的平台消息/更新身份，不能用正文或显示名代替。

同一身份同时保存 `kind + text` 的 SHA-256 摘要；同一 ID 换了正文或操作类型返回 `conflict`，不执行。摘要不是加密，也不是匿名化保证。

```text
~/.tau-personal/
  routes.jsonl
  sessions/<session UUID>.jsonl
  requests/<conversation key 的 SHA-256>.jsonl
```

请求日志使用标准 Tau CustomEntry 和原子 batch，保存版本、身份、摘要、session ID、取消目标及阶段/状态。它与会话日志分开，避免破坏 G2 的单写者前缀检查；不复制 prompt、回复、思考、原始 Provider 错误或凭证。

### 提交顺序

1. `accepted` 确认后才加入内存队列或执行取消控制。
2. `started` 确认后才允许进入 `PersonalAgent.run()`。
3. 会话结束并完成 G2 清理后，提交 `finished`，再解析 ticket 和发布完成事件。

若写入后 ACK 丢失，使用同一个稳定 entry ID 核对完整日志，确认是精确的已提交记录则不重复写入。无法确认就停用 worker；不猜测“既然报错就一定没写进去”。接纳操作被调用方取消时也保守停用，避免留下未拥有的后台工作。

`Submission.status="unavailable"` 不保证该 ID 没有写到磁盘，应重开并读取真实状态，而不是更换 ID 后自动重跑。

### 重启语义

日志记录的身份保留到该日志生命周期结束，不自动按时间删除：

- 已完成：返回旧状态，不重新调用模型或工具。
- 仅 accepted：追加 `not_run`，不自动恢复队列。
- 已 started 但未 finished：追加 `interrupted`，副作用状态可能未知，不自动重跑。
- 未结算的取消控制：标记 `interrupted`，绝不在新进程里重新取消当前任务。

因此它是持久去重日志，**不是跨重启的可执行任务队列，也不是 exactly-once 保证**。直接删除日志会丢失对应去重历史；已经存在但为空、损坏、缺结束换行、版本/聊天不符或阶段非法的日志会拒绝加载，不自动覆盖。

当前只限制等待队列和回复缓存；日志与去重索引仍随历史请求数增长，原子 batch 也会复制已有文件，暂不面向高吞吐或无限历史规模。

## 结果、展示与送达分开

`RequestTicket.wait()` 使用 shield，取消等待者不会取消请求本身。真正取消必须提交带身份的 cancel 控制，停机则调用 `aclose()`。

成功结果仅从本次 Harness 的助手 `message_end` 事件提取普通文本；不回传思考或原始工具结果。`succeeded` 只表示本地 Agent 和结果记录完成，**不代表 Telegram 已收到消息**。

- 保留最近 256 个完成 ticket 的内存结果，避免回复缓存无限增长。
- 较老或重启后的重复请求仍返回持久状态，但 `reply` 为 `None`，不会自动重发历史消息。
- 发送失败不得重新执行 Agent。G4 若需可靠发送重试，应单独设计发送状态/outbox，不把去重日志当成送达回执。

worker 的 `subscribe()` 是同步、轻量的状态观察接口；普通观察者异常保留在 `last_observer_error`，不影响结果。声明为 async 的观察者会被拒绝，防止忘记 await。异步网络收发应在 worker 外等待 ticket 或消费适配器自己的通知队列；不在准入锁内请求 Telegram。

## 生命周期

使用异步 context manager 或显式 `start()` / `aclose()`：

- 关闭开始后立即拒绝新输入。
- 取消活动运行并等待清理，等待请求结算为 `not_run`。
- 即使关闭的调用方被取消，也等待独立的清理任务完成，再传播取消。
- 关闭可重复调用，等待已拥有的运行任务结束；Provider 仍由创建它的未来应用入口关闭。
- 这不是硬实时退出保证：不合作的工具、回调或阻塞的磁盘 I/O 仍可能延长清理。

请求错误、通知错误、基础设施故障分别通过 outcome、`last_request_error`、`last_observer_error`、`failure` 暴露。未来 Bot 只向用户发安全的状态描述，不直接发送这些异常的 traceback 或原始错误文本。

## API 示例（fake，不连接真实服务）

```python
from pathlib import Path

from tau_ai import FakeProvider
from tau_personal import (
    AgentRequest, ConversationWorker, PersonalAgentConfig,
    PersonalSessionStore, RequestIdentity,
)


async def example(private_root: Path, workspace: Path) -> None:
    # 空 FakeProvider 会生成模型错误结果，用于验证故障仍可被正常消费。
    provider = FakeProvider([])
    store = PersonalSessionStore(private_root)
    agent = await store.open(
        "demo", config=PersonalAgentConfig(model="fake", cwd=workspace), provider=provider
    )
    async with await ConversationWorker.load(
        agent, conversation_key="demo", receipt_storage=store.request_storage("demo")
    ) as worker:
        submission = await worker.submit(AgentRequest(
            RequestIdentity("telegram:fake-bot", "demo", "1"), "解释 Harness"
        ))
        if submission.ticket is not None:
            outcome = await submission.ticket.wait()
            print(outcome.status)
```

`private_root` 应为专用临时测试目录；这不是可登录 Telegram 的入口，尚无鉴权、polling、平台 offset 管理、真实发送或 Bot CLI。

## 验证

```bash
uv run pytest tests/test_personal_worker.py tests/test_personal_agent.py tests/test_personal_sessions.py tests/test_agent_harness.py tests/test_agent_loop.py tests/test_agent_turns.py tests/test_coding_tools.py tests/test_session.py tests/test_tool_history.py tests/test_coding_session.py tests/test_package_metadata.py
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run tau --version
git diff --check
```

本轮实际结果：

- G3 前 G1/G2 的 63 项基线通过；新增测试先因 API 不存在按预期导入失败。
- 新增 38 项 G3 测试通过，上述定向回归共 430 项通过。
- Ruff、格式、mypy、原 CLI 版本和 diff 空白检查通过；wheel 测试验证新模块打包；G3 测试也以 `-W error` 通过，检查未等待 coroutine 等警告。
- 两个独立 Python 进程使用同一个临时数据目录：进程 1 为 `accepted / succeeded`，模型调用 1 次；进程 2 为 `duplicate / succeeded`，模型调用 0 次，无自动重发。
- 未运行全量 pytest、真实 Telegram 或真实 Provider；未使用真实凭证/私聊数据，未 commit、push 或发布。

随后 G4 已完成官方实现核对、私聊鉴权、polling、命令与保守 outbox 的代码/离线验证，见 [配置指南](bot-g4-telegram.md)。真实账号 smoke test 仍未执行，不能把离线通过当成线上验证。
