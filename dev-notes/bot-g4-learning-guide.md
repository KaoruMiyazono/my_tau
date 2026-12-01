# G4 源码学习：一条 Telegram 消息怎样变成 Agent 任务

这不是另一份配置说明，而是一份对照真实代码的阅读路线：**从收到消息开始，理解任务如何执行、结果如何持久化、回复如何发送，以及失败后为什么不能随便重试。**

范围是本轮 Telegram 接入新增的代码，以及它与 G1–G3 的接线。启动步骤、环境变量、官方协议核对与交付记录见 [G4 实现与启动指南](bot-g4-telegram.md)。本文不代表真实 Telegram/模型服务已验证，也没有要求你提供真实密钥。

## 1. 先理解：G4 没有重新写一个 Agent

G1–G3 已经具备：

- G1：用 `AgentHarness` 调模型、执行 Tau 四工具，消费类型化事件。
- G2：把消息写入会话历史，恢复上下文，并维护聊天到 session 的映射。
- G3：给请求加有界队列、持久去重、取消控制和故障隔离。

G4 的问题是：怎样把这些能力安全地接到一个会断线、会重复投递、发送结果还可能不明确的聊天平台上？

```text
Telegram 用户
    │ update
    ▼
TelegramClient                         平台 HTTP 协议
    ▼
TelegramApplication + TelegramState    鉴权、命令、输入登记、结果待发
    │ AgentRequest
    ▼
ConversationWorker                     排队、去重、执行状态
    ▼
PersonalAgent                          运行预算、会话接线、取消清理
    ▼
AgentHarness → Agent loop → Provider / Tau 工具
```

`tau_personal` 是应用层，不是新的底层 Agent 框架。它复用 `tau_agent` 的引擎与存储原语，也复用 `tau_coding.tools` 的工具工厂；没有把 Telegram 逻辑塞进 Harness，没有依赖 Akashic，也没有接管原 `tau` CLI/TUI。

**先记住一句话：G4 改的是 Agent 的入口、任务协调和结果出口，不是模型思考/工具循环本身。**

## 2. 新增文件地图：各自回答什么问题

路径均相对项目根目录；点击文件后，优先按右侧函数名定位，不必从第一行死读到底。

| 文件 | 负责回答的问题 | 优先阅读 |
| --- | --- | --- |
| [`channels/telegram/app.py`](../src/tau_personal/channels/telegram/app.py) | 谁能使用？消息去哪？任务结束后怎么办？ | `handle_update`、`_get_worker`、`_watch` |
| [`channels/telegram/client.py`](../src/tau_personal/channels/telegram/client.py) | 怎样正确、安全地调用 Bot API？ | `_call`、`get_updates`、`send_message` |
| [`channels/telegram/state.py`](../src/tau_personal/channels/telegram/state.py) | 消息是否见过？回复处于什么状态？重启怎样恢复？ | `claim`、`finish`、`take`、`load` |
| [`application/cli.py`](../src/tau_personal/application/cli.py) / [`config.py`](../src/tau_personal/application/config.py) | 配置从哪来？谁创建和关闭资源？ | `main`、`load_environment`、`run_bot` |
| [`__main__.py`](../src/tau_personal/__main__.py) | 为什么 `python -m tau_personal` 也能启动？ | 模块入口 |
| [`runtime/worker.py`](../src/tau_personal/runtime/worker.py) | 如何复用已有任务层？本轮修了什么？ | `submit`、`_serve`、`_execute` |
| [`pyproject.toml`](../pyproject.toml) | 命令行名称怎样映射到 Python 函数？ | `[project.scripts]` 中的 `tau-personal` |

建议顺序：**先读一条成功消息 → 再读状态机 → 最后读失败和关闭路径。**第一次不要同时追完所有异常分支。

## 3. 追一条成功消息：两条异步支线

假设 Bot ID 为 `123`，允许的本人 user/chat ID 均为 `7`，新消息 ID 为 `101`，正文为“解释 Harness 的取消流程”。这些都是教学用假数据。

### 3.1 接收支线：先鉴权、登记，再提交

从 `TelegramApplication._poll_loop()` 开始：

```text
client.get_updates(offset=...)
  → handle_update(update)
      → 检查 message / from / chat
      → 检查本人 ID、private、非 bot、消息时间
      → _action(text) 区分普通文本和命令
      → state.claim(101, "prompt", text)
      → _get_worker()
      → worker.submit(AgentRequest(...))
      → state.admit(101)
      → create_task(_watch(101, ticket))
  → offset = update_id + 1
```

关键不是函数名字，而是顺序：

1. **未授权输入不能先触发会话加载或模型调用。**
2. `claim()` 先持久化消息身份，避免重复消息再次触发操作。
3. `submit()` 返回接纳状态和 ticket，不在这里等完整模型结果。
4. ticket 由独立 `_watch()` 等待；polling 因而能继续接收下一条 `/cancel`。

如果写成“在消息处理函数里直接 `await agent.run(text)`”，当前请求没结束之前，这个串行 polling 调用链就无法及时处理后续取消消息。

注意：`state.admit()` 是提交成功后登记“已接纳”的反馈，不是 Agent 的启动开关。Worker 何时开始执行由它自己的任务调度决定，不能把通知写入与真实执行当成一个原子动作。

### 3.2 身份怎样跨层传递

这条消息对应：

```text
conversation_key = "telegram:123:7"
RequestIdentity(
    platform="telegram:123",
    conversation_key="telegram:123:7",
    message_id="message:101",
)
```

对照 [`runtime/requests.py`](../src/tau_personal/runtime/requests.py) 的 `RequestIdentity`。身份里不放 Bot Token；不同 Bot/聊天不能只靠裸 `message_id` 混在一起。

另外有两个容易混淆的编号：

- `update_id`：平台更新游标，用于 polling 确认。
- `message_id`：聊天中的消息身份，用于业务去重。

它们不是同一件事。**知道某个 update 已拉取，不等于知道其中的任务是否执行或回复是否送达。**

### 3.3 执行支线：真正调用 Harness 的位置

接着跳到 `ConversationWorker._serve()`：

```text
取出一个 job
  → ledger.start(identity)
  → _execute(job)
      → PersonalAgent.run(text)
          → _drain(text)
              → journal.prepare(...)
              → harness.prompt(text)
                  → run_agent_loop(...)
                      → provider.stream_response(...)
                      → 若模型请求工具：tool.execute(...)
              → journal.flush()
  → ledger.finish(identity, outcome.status)
  → resolve(ticket, outcome)
```

进一步源码位置：

- [`runtime/agent.py`](../src/tau_personal/runtime/agent.py)：`run`、`_drain`。
- [`harness.py`](../src/tau_agent/harness.py)：`prompt`、`_run`。
- [`loop.py`](../src/tau_agent/loop.py)：`run_agent_loop`、`_assistant_events`、`_run_tool`。
- [`tools.py`](../src/tau_coding/tools.py)：`create_coding_tools` 与具体 executor。

模型可能多轮调用工具，也可能直接回答；不是每次消息都会执行 `read` 或 `bash`。

`_drain()` 中虽然是 `async for _event ...: pass`，但并不等于事件被丢弃：Harness 在 yield 前会通知 subscribers，G2 journal 和 G3 worker 正是通过订阅拿到消息。循环的作用是把这次运行持续消费到底。

### 3.4 结果支线：完成后只排队回复，不重新运行

```text
_watch(101, ticket)
  → await ticket.wait()
  → 根据 RequestOutcome 选回复文本或安全失败说明
  → state.finish(101, text, status)
      → 回复 chunks 入 outbox + 输入完成标记一起提交

_send_loop()
  → state.take()                 # 先持久化 sending
  → client.send_message(...)     # 再做网络发送
  → state.sent(...)              # 成功后保存 Telegram message ID
```

这里没有再次调用 `agent.run()`。**重新发送现成文本，与重新生成文本、重新执行工具，是不同的动作。**发送失败不能通过再跑一次 Agent 来“修复”。

## 4. 启动链：对象创建，不等于会话或模型已运行

后续已增加 [单文件配置入口](bot-config-file.md) 和 [C1 逐请求预算门禁](bot-c1-context-budget.md)。执行/持久化边界保持；C1 只在借用的 Provider 前检查，不改核心工具循环或删历史。

对照 `cli.main()` 和 `run_bot()`：

```text
main
  → argparse 解析参数
  → 检查 --allow-host-tools（只读 --check-config 除外）
  → --config 时 load_config_file 读取显式 TOML；否则 load_environment 读取专用变量
  → 构造 TelegramSettings
  → 若 --check-config：返回，不连网、不写运行状态
  → asyncio.run(run_bot(...))
      → runtime_lock(data_dir)
      → 创建 TelegramClient、Provider、Application
      → app.start()
          → getMe 核对 Bot 身份
          → getWebhookInfo；存在 webhook 则拒绝
          → 恢复 TelegramState
          → 启动 sender
      → app.run() 启动 poller 与监督等待
```

三个“准备好了”必须区分：

- `--check-config` 通过：配置形状有效，不代表密钥有效。
- 终端出现 `Telegram ready`：Telegram 启动检查完成，不代表模型 API 已验证。
- `_get_worker()`：收到需要 Worker 的授权操作时才加载/创建 Agent 与会话；`/new` 则走显式新建路径。

`/help`、`/status` 不需要加载 Agent 会话。启动时恢复的是本应用的 inbox/outbox，可能继续发送本人已排队的回复；不是自动运行旧模型任务。

## 5. 三类持久化：为什么不是一个 JSONL 包办

| 记录 | 主要内容 | 不能用来证明什么 |
| --- | --- | --- |
| G2 session history | 用户、助手、工具结果等标准消息 | 有历史不等于某条 Telegram 回复已送达 |
| G3 request ledger | 请求身份、摘要、accepted/started/finished、结果状态 | finished 不等于用户已收到答案 |
| G4 inbox/outbox | 平台输入登记、回复正文分段、发送进度 | 本地 pending 不等于远端一定没执行过其他动作 |

另有 `routes.jsonl` 维护聊天到当前 session 的映射。**聊天、session、request、delivery 是四个不同概念。**一次聊天能有多个旧 session，一条普通请求通常还会有 ack 与 final 两条 delivery。

它们分开，既因为问题不同，也为了保持单写者边界：Telegram sender 不应直接向 Agent 的会话日志插入发送状态。

但分开不等于跨文件全局事务。G3 已完成、G4 还没保存回复时也可能崩溃。当前实现对此保守提示中断，不自动补跑工具。

此外，历史不是长期事实记忆；当前上下文限制也不是自动压缩或删历史。详见 [G2 记录](bot-g2-sessions.md)。

## 6. 输入状态机：`completed` 不一定代表执行成功

在 `telegram_state.py` 中，输入大致有这些迁移：

```text
首次见到 → claimed
             ├─ 普通 prompt 提交成功 → admitted → completed
             └─ help/status/new/拒绝等 ─────────→ completed
```

因此 `completed` 的意思是“这条输入在前端已有结论”，不是“模型成功执行”，更不是“用户收到回复”。

### 6.1 `claim()` 为什么还存 digest

`message_id` 已存在时：

- action 和正文摘要一致：返回 `False`，不重复处理。
- 同一身份却带不同内容：抛持久化冲突，不假装是新任务。

摘要由 `[action, text]` 的 JSON 编码计算 SHA-256 得到。这里的哈希是身份一致性检查，不是加密；G2 历史和 G4 outbox 仍可能包含完整私有文本。

### 6.2 `finish()` 为什么一次保存两个事件

有回复时，它在同一 batch 中写入：

```text
Queued("101:final", chunks)
Finished(message_id=101, status=..., has_reply=True)
```

避免出现“输入已经标记完成，但本地回复从未入队”的半套状态。积压拒绝允许 `text=None`，此时只记录完成、`has_reply=False`，不额外制造待发消息。

这一原子性仅覆盖本地该 batch，不覆盖此前的模型执行、session 切换或 Telegram 远端发送。

### 6.3 恢复不是重放任务

`TelegramState.load()` 会：

1. 校验 bot/user/chat 绑定、版本、entry 链和事件迁移。
2. 把残留 `sending` 标记为送达不明。
3. 对未完成输入登记中断说明，不再次执行原命令。

旧 `/new` 可能已经改过 session 路由，因此不能在恢复时无脑调用一次 `_new_session()`。

## 7. 输出状态机：为什么网络超时不能直接重试

每条 delivery 由 `message_id:ack` 或 `message_id:final` 标识，正文可分成多个 chunk。

```text
pending → sending → sent（该 delivery 的所有分段都完成）
             │
             ├─ 当前段成功但还有后续段 → pending，index 前进
             ├─ 明确 429 拒绝、允许再试 → pending，保留当前 index
             └─ 拒绝或送达不明 → failed，不继续后续段
```

### 7.1 `take()` 不是普通的“从队列拿一个值”

它在返回 `SendAttempt` 前，已经把 `sending` 写入磁盘。

否则可能发生：网络已送出，进程在写任何记录前退出；重启后仍以为从未尝试，导致重复发送。

不过，先写 `sending` 也不能消除所有歧义：写完后、真正调用 API 前就退出，同样会被保守归为不明。这是有意选择“可能少发一次”，而不是冒险重复。

### 7.2 两种错误的证据不同

**明确 429 + 合法 `retry_after`：**服务端拒绝了这次请求，可以等待后有限重试当前文本；同一段最多尝试 3 次，不调用模型。

**超时、5xx 或异常响应：**可能没送出，也可能已送达但 ACK 丢了。当前实现记为未确认，不自动重发。

所以不能概括为“所有网络错误都做指数重试”。polling 拉取和具有发送副作用的 `sendMessage`，重试政策不同。

### 7.3 长文本为什么按 UTF-16 切分

Python 中 `len("😀") == 1`，但这个字符占 2 个 UTF-16 单位。`split_message()` 按保守的 3500 单位切分，最多 10 段，并在需要时追加截断提示。

还要关注：纯文本发送、不启用 Markdown/HTML parse_mode、禁用链接预览、不直接把思考事件和工具事件转发成聊天消息。模型正常回答中引用代码，与前端无条件倾倒原始事件，是两回事。

## 8. 持久化核心：先试迁移，再提交，最后发布内存状态

`TelegramState._write()` 是值得单独学习的函数：

```text
复制当前 inputs / deliveries
  → 对副本逐个 _apply(event)，检查迁移是否合法
  → 构造有 parent_id 链的 CustomEntry batch
  → _append(batch)，确认磁盘提交
  → 用副本替换当前内存状态
  → changed.set() 通知 sender
```

这样做可以避免“内存里已经完成了，磁盘其实没保存”的假成功。

`_apply()` 不只是恢复 helper：实时写入和重启读回都使用同一套迁移规则，例如不允许对未进入 `sending` 的段直接写 `sent`。

文件开头的 `_Claim`、`_Queued`、`_Sent` 等是 Pydantic 事件模型；`type` 是区分事件种类的标签。`TypeAdapter` 负责把 JSON 数据还原成对应类型，`strict=True` 和 `extra="forbid"` 避免恢复时悄悄转换错误类型或吞掉陌生字段。**结构校验**由这些模型负责，**当前状态是否允许这次操作**则由 `_apply()` 负责；两者不能互相替代。

`_append()` 还处理一个反直觉情况：**抛异常不代表写入一定没成功。**

存储可能已提交 batch，随后才报错。此时重新读取：若结果恰好等于“原前缀 + 本 batch”，就承认提交；否则报 `SessionPersistenceError`，不盲目继续追加。

这里复用 Tau `JsonlSessionStorage` 的原子 batch。append-only 指逻辑上保留原历史；底层可以是临时文件、fsync、原子替换，并不是每次只调用物理 append。

## 9. `/cancel` 和 `/new`：取消请求不是清理完成

### 9.1 `/cancel` 为什么不能排在普通任务后面

如果活动工具正在等待，而取消也进入 FIFO 尾部，它就要等被取消对象结束后才生效。

实际接线是 `AgentRequest(..., kind="cancel")`，由 G3 `submit()` 的控制分支直接处理：持久化控制身份，绑定当前活动请求，再调用 `PersonalAgent.cancel()`。

它不清空普通等待队列。旧取消消息重启后也不能重新指向新的活动任务。

### 9.2 取消具体怎样传到引擎

`PersonalAgent.cancel()` 先设置 Harness 的合作式取消 token，再取消 drain task。

先设 token 是为了让 Harness 在清理时知道这是中断，并通过事件通知持久化订阅者补齐悬空工具结果。**补一个“中断结果”是修复历史结构，不是再次执行工具，也不是回滚工具副作用。**

“已请求取消”和“已等待工具退出、历史清理完毕”是两个时间点。

### 9.3 `/new` 为什么要等待旧 worker 和 watcher

正常成功路径：

```text
登记 /new 输入身份
  → await old_worker.aclose()
      → 取消活动请求
      → 未开始的等待请求结算为 not_run
      → 等待活动执行与清理结束
  → await 旧 reply watchers
  → store.new(...) 发布新 session 路由
  → 创建新 worker，仍用同一聊天 request log
  → 完成 /new 输入并排队确认文本
```

不能仅把 `self._agent` 指向新对象：旧工具、旧 watcher 可能还活着。

也不能换掉去重日志，否则换 session 后旧消息可能又被当成首次请求。旧历史不会被删除，旧 outbox 也不是被 `/new` 自动清空。

## 10. 本轮关闭卡住的 bug：Event 是门铃，不是消息计数器

本轮对已有 Worker 的业务修复只有一个条件：

```python
if not self._queue and not self._closing:
    self._wake.clear()
```

原来少了 `and not self._closing`。危险时序如下：

```text
Worker 正在执行唯一的活动请求，等待队列为空
  → 关闭方设 _closing=True，并 _wake.set()
  → 活动请求结束
  → 原逻辑只见“队列为空”，把 _wake.clear()
  → 下一轮等待 _wake.wait()
  → 关闭信号已被清掉，关闭方却正在等 Worker 结束
```

`asyncio.Event.set()` 不会累加次数。活动运行期间门铃本来就可能是亮的，再 `set()` 也不会保存第二份通知。

修复让关闭意图保留到下一轮 `_serve()` 检查 `_closing` 后退出。

通用经验：**`_closing` 是事实状态，Event 是唤醒提示。不要根据一个局部事实“队列为空”，抹掉另一个事实“需要退出”的通知。**

回归测试在 [`test_personal_worker.py`](../tests/test_personal_worker.py) 的 `test_closing_active_request_with_empty_queue_does_not_lose_shutdown_wakeup`。

## 11. 异步对象与资源所有权：谁创建，谁等完

### 11.1 三个 Python 概念

| 概念 | 在这里的作用 | 不代表什么 |
| --- | --- | --- |
| `Protocol` | `TelegramAPI` 描述可替换的客户端接口，测试可注入 Fake | 不自动实现鉴权，也不是必须继承的基类 |
| `create_task` | 让 polling、sending、结果等待拥有独立执行进度 | 任务脱离调用栈后就可以不管 |
| `shield` | 避免等待者的取消自动传播给被等待的 Future/Task | 外层不会被取消，或任务一定成功 |

`RequestTicket.wait()` shield 的是结果 Future：取消一个“等结果的人”，不应把 Worker 的任务所有权一起夺走。真正取消工作需走明确的控制 API。

### 11.2 谁拥有哪些资源

```text
CLI / run_bot
  ├─ 拥有 TelegramClient、Provider
  └─ 拥有 Application
      ├─ poller
      ├─ sender
      ├─ reply watchers
      └─ worker（进一步拥有执行与清理任务）
```

Application 借用客户端与 Provider，不负责关闭它们。`AsyncExitStack` 按注册的逆序执行关闭：先 app，再 Provider，再 Telegram client；最后才释放本机进程锁。

`aclose()` 用独立 close task 和 shield 等待清理，避免调用方取消后遗留后台工作。关闭还会读取任务结果/异常，不把“Task exception was never retrieved”当日志噪音忽略。

不要把 `gather(..., return_exceptions=True)` 一概当成吞异常：要结合 `failure`、done callback、ticket 和清理语义判断错误是否仍然可见。

### 11.3 几种锁保护的不是同一件事

| 位置 | 保护范围 |
| --- | --- |
| CLI `flock` | 防止同一数据根目录同时运行第二个本机 CLI 进程 |
| App `_handler_lock` | 串行处理输入，避免 `/new` 切换与新消息接纳互相穿插 |
| Worker `_lock` | 协调队列、活动任务指针与请求登记 |
| State `_lock` | 避免 sender 和 handler/watcher 同时破坏输入/发送状态迁移 |

`asyncio.Lock` 只能协调相关事件循环任务，不是跨进程执行锁。还有一个关键落点：Worker 在锁外等待 `_execute(job)`，App 的普通提交也不在 handler 中等模型完成，所以取消可以被接纳。`/new` 刻意等待清理，是会话切换的串行屏障。

## 12. 故障隔离：哪些错误结束请求，哪些错误停止接纳

| 失败位置 | 当前处理 | 理由 |
| --- | --- | --- |
| 模型没有正常完成 | G3 转成失败 outcome，给安全说明 | 单次失败不必杀死服务 |
| G2 会话 flush | `storage_error`，Worker 保持服务能力 | 停掉本次请求，后续仍需检查/协调持久化 |
| G3 请求账本提交不明 | Worker 不再接纳，暴露 `failure` | 去重状态不可信时不能继续冒险执行 |
| 普通回复送达不明 | 停止该 delivery，不重跑 Agent | 避免重复发送与重复工具副作用 |
| G4 inbox/outbox 提交无法确认 | 前端记录 failure 并停止 | 不能假装输入和发送进度仍可靠 |
| polling 明确 409 冲突 | 停止，不无限抢占 | 防止多个实例争抢同一 Bot |

“捕获异常”本身不是可靠性；需要说明错误之后系统还能安全做什么。

发送积压也是故障传播的一种形式。除了 G3 的 1 个活动请求 + 8 个等待请求，G4 还用 `pending_count + len(watchers)` 做发送侧准入保护。否则模型队列虽有界，拒绝提示和结果回复却能无限堆积。

达到积压阈值时通常只先发一次提示，后续可只登记拒绝。`/cancel`、`/new` 仍可执行但可能省略回复；32 是准入阈值，不是所有并发完成结果的硬总量上限。日志和索引仍会增长。

## 13. 安全边界：白名单为什么必须在最前面

`handle_update()` 同时检查数字 `from.id`、数字 `chat.id`、`is_bot is False` 和 `chat.type == "private"`，不信任显示名。

顺便学一个 Python 细节：`bool` 是 `int` 的子类，所以 `positive_int()` 用 `type(value) is int`，不能仅靠 `isinstance(value, int)`。

还有三组不能混淆的边界：

1. **新消息与旧积压**：按启动整秒过滤旧消息；秒级边界不精确，也依赖机器时钟。旧消息不是可靠离线任务队列。
2. **本机锁与分布式锁**：`flock` 只保护当前数据根目录，不阻止另一台机器/另一个根目录使用同一 Bot Token。
3. **身份授权与操作系统隔离**：白名单解决“谁能发请求”，不解决“工具能访问哪些文件”。`cwd`、prompt 和 `--allow-host-tools` 都不是沙箱。

Bot API 的 Token 在 URL 路径里，因此不能随便打开 HTTPX INFO 请求日志。传输错误也不能直接 stringify 后发到聊天；CLI 只输出安全类别/数字码，Provider 错误和原始 traceback 不直接转发。

客户端固定官方 HTTPS 端点，并逐次请求禁重定向；即便注入的 HTTP 客户端默认允许 redirect，也不跟随带 Token 的跳转。

## 14. 用测试学代码：先读断言，再追实现

下表中的测试不是“覆盖率装饰”，而是在保护可观察行为。

| 想理解的问题 | 文件与测试名 |
| --- | --- |
| 陌生人是否连会话都创建不了？ | [`test_telegram_app.py`](../tests/test_telegram_app.py)：`test_unauthorized_group_old_and_edited_messages_never_open_session` |
| 重复输入、重启后输入会不会再调模型？ | 同文件：`test_prompt_reply_and_duplicate_do_not_rerun_model` |
| 取消未清理完时，新 session 能否提前出现？ | 同文件：`test_cancel_and_new_wait_for_old_agent_cleanup` |
| 已送达但 ACK 丢失，重启会不会再发？ | 同文件：`test_unknown_delivery_after_server_acceptance_is_not_resent_on_restart` |
| 会话保存失败是否把 Bot 永久弄死？ | 同文件：`test_session_flush_error_reaches_bot_as_safe_failure_without_stopping_poll_frontend` |
| 回复与输入完成是否一起保存？ | [`test_telegram_state.py`](../tests/test_telegram_state.py)：`test_reply_and_input_completion_are_one_confirmed_batch` |
| 客户端会不会跟随泄露 Token 的重定向？ | [`test_telegram_client.py`](../tests/test_telegram_client.py)：`test_even_borrowed_clients_never_follow_token_bearing_redirects` |
| Provider 关闭前是否已清理 app 任务？ | [`test_telegram_cli.py`](../tests/test_telegram_cli.py)：`test_runtime_cancellation_joins_app_tasks_before_closing_provider` |

在项目根目录，可以先跑小范围，不需要配置真实 Token 或模型密钥：

```bash
uv run pytest tests/test_telegram_app.py -k 'duplicate or cancel_and_new'
uv run pytest tests/test_telegram_state.py
uv run pytest tests/test_personal_worker.py -k 'shutdown_wakeup'
uv run pytest -W error tests/test_telegram_client.py tests/test_telegram_state.py tests/test_telegram_app.py tests/test_telegram_cli.py
```

这些是建议自行复现的命令，不是本文档改动重新执行了所有测试的声明。

特别值得读 `test_end_to_end_with_real_adapters_and_mock_http_streams`：它用真实 Telegram 适配器、真实 OpenAI-compatible SSE 解析和 Harness，但由 `MockTransport` 拦截全部 HTTP。它验证了应用接线与四工具定义传递，**不证明真实网络、真实凭证或真实模型工具行为可用**。

## 15. 学完后，用五个练习检查是否真的理解

### 练习一：画出三张状态表

分别列出输入、Worker 请求、delivery 的状态；解释为什么“输入 completed”“请求 succeeded”“delivery sent”不能互换。

### 练习二：推演四个退出点

不用真的杀进程，先对照 `load()` 推演：

| 退出位置 | 应能解释的恢复行为 |
| --- | --- |
| 输入 claim 后、Worker 提交前 | 提示中断，不自动执行原输入 |
| G3 finished 后、G4 finish 前 | 可能已有模型/工具结果，但不保证自动补发正文 |
| sending 写完、网络调用前 | 仍保守当作不明，可能少发，而不是冒险重复 |
| 远端送达后、本地 sent 保存前 | 不自动重发；“没存到 ACK”不能证明没送达 |

再想一层：如果一次输入连 claim 都没有落盘，重启后的旧消息时间过滤会怎样影响它？不能承诺它一定会自动执行。

### 练习三：纸面设计 `/ping`

只画接线，不修改业务代码：本人 `/ping` 返回固定文本，不调用模型。你需要改哪个分类函数？在哪登记身份和排队回复？为什么不能跳过鉴权，也不必新建一个通用命令框架？

### 练习四：解释一处 `await`

任选 `await worker.aclose()`、`await ticket.wait()`、`await state.sent()`，说明：等的是什么、谁拥有对象、等待者取消时会怎样、失败是否允许继续。

### 练习五：准备一段可验证的项目讲解

不要只说“做了 Telegram Agent”。尝试用自己的话回答：

> 我保留了 Tau 的 Harness/Provider/工具边界，在应用层接入个人私聊。难点不是调 API，而是输入重复、执行副作用和回复送达不同步；因此把任务状态与发送状态分开，采用先登记、再执行/发送及保守恢复，并用 Fake 与 HTTP Mock 测试失败窗口。

随后补充真实限制：目前单进程、非沙箱；没有长期事实记忆、自动压缩、持久任务重放或 exactly-once；真实账号和模型联调仍待完成。

能指出相关函数、断言和反例，比背出这段话更重要。

## 16. 最后应形成的四个判断

1. **工具能力来自原有 Harness 和工具 executor，不来自 Telegram API。**
2. **输入去重、执行成功、消息送达是独立问题，不能用一个 completed 表达全部。**
3. **副作用系统先判断证据和重试边界，再谈“出错自动重试”。**
4. **异步可靠性依赖明确的任务 owner、可等待的清理和持久化不变量，不只是多写几个 create_task。**

后续继续读 [G1](bot-g1-harness.md)、[G2](bot-g2-sessions.md)、[G3](bot-g3-worker.md) 补底层细节，再按 [G4 启动指南](bot-g4-telegram.md) 进行你自己的真实联调。不要把真实 Token、API Key 或私有会话数据放进学习笔记、测试或提交中。
