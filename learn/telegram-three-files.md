# Telegram 接入的三个核心文件：从收到消息到回复送达

本文对照当前源码，详细介绍：

- `src/tau_personal/channels/telegram/app.py`
- `src/tau_personal/channels/telegram/client.py`
- `src/tau_personal/channels/telegram/state.py`

目标不是逐行翻译，而是理解三个文件分别负责什么、它们怎样合作，以及发生取消、网络失败或进程重启时为什么要这样处理。

## 先记住一句话

- **`telegram_client.py`：负责跟 Telegram 的 HTTP API 通信。**
- **`telegram_state.py`：负责把平台输入和待发回复的状态保存下来。**
- **`telegram_app.py`：负责鉴权、轮询、调度 Agent、组织回复和关闭任务。**

整体关系：

```text
Telegram Bot API
      ↕ HTTP
TelegramClient                  网络协议适配
      ↕ TelegramAPI protocol
TelegramApplication             应用协调、授权、异步任务
      ├── TelegramState          Telegram 输入与 outbox 状态
      ├── PersonalSessionStore   聊天对应的 Agent 会话
      ├── ConversationWorker     排队、去重、单请求执行
      └── PersonalAgent          Tau Harness + 模型 + 工具
```

它们不是三个 Agent：Agent 核心仍是 `PersonalAgent → AgentHarness → Agent loop`。这三个文件是在 Agent 外围接上 Telegram。

## 一条普通消息的完整流程

假设本人给 Bot 发一条私聊文本：

```text
Telegram 返回 update
  ↓
TelegramClient.get_updates()
  ↓
TelegramApplication._poll_loop()
  ↓
handle_update(update)
  ├─ 校验 user ID、chat ID、私聊类型、消息时间
  ├─ TelegramState.claim()：持久登记输入，做平台消息去重
  ├─ _get_worker()：必要时才加载 Agent 会话和 Worker
  ├─ worker.submit(AgentRequest(...))：请求进入 G3 Worker
  ├─ TelegramState.admit()：把“已接收”确认放入 outbox
  └─ 创建 _watch()：异步等待请求结果
            ↓
       ConversationWorker
            ↓
       PersonalAgent.run()
            ↓
       AgentHarness → 模型 / Tau 工具
            ↓
       RequestOutcome
            ↓
       _watch() → TelegramState.finish()：保存最终回复到 outbox
            ↓
       _send_loop()
         ├─ TelegramState.take()：先记录“正在发送”
         ├─ TelegramClient.send_message()
         └─ TelegramState.sent()/retry()/failed()
```

这里有三个不同的完成边界：

1. Agent 已生成结果。
2. 本地已经保存了待发送回复。
3. Telegram 已确认接收回复。

前一步不代表后一步一定成功。尤其是网络超时：Telegram 可能已经收到，但本地没有收到确认，所以不能简单重发，更不能为了重发而重新跑 Agent 和工具。

---

# 一、`telegram_app.py`：应用协调者

文件：`src/tau_personal/channels/telegram/app.py`

## 1. 它负责什么

`TelegramApplication` 把几类对象接起来：

- `TelegramClient`：执行 Telegram API 请求。
- `TelegramState`：保存 inbox/outbox 状态。
- `PersonalSessionStore`：把聊天 key 路由到持久化 Agent 会话。
- `ConversationWorker`：排队、去重、执行请求、给出结果。
- `PersonalAgent`：实际调用 Tau Harness、Provider 和工具。

应用注入 `client` 和 `provider`，而不是自己从全局环境中发现它们。Provider 的创建和关闭由 CLI 外层拥有；Application 主要负责自己创建的 polling、sender、watcher、worker 等任务。

## 2. `TelegramSettings`：运行时明确配置

`TelegramSettings` 包含：

- `user_id`：允许使用 Bot 的本人数字 ID。
- `chat_id`：允许的私聊数字 ID。
- `model`：显式模型名。
- `cwd`：Agent 工作目录，必须存在。
- `data_dir`：个人状态目录。
- `poll_timeout`：long polling 等待时长，范围为 1 到 50 秒。

这里要求显式 ID，而不是第一次发消息的人自动成为管理员。`cwd` 只是工具的工作目录，不是 OS 沙箱。

## 3. `start()`：启动前检查，不立即启动 Agent

`start()` 大体做这些事：

1. 防止重复启动或在关闭中启动。
2. 记录本次进程启动时间。
3. 调用 `get_me()`，确认 Telegram 返回的 Bot 身份。
4. 调用 `webhook_active()`；若已有 webhook，就拒绝启动 polling，不擅自删除 webhook。
5. 生成聊天 key：`telegram:<bot_id>:<chat_id>`。
6. 用 bot/user/chat ID 加载 `TelegramState`，确保磁盘状态绑定的是当前 Bot 和授权对象。
7. 启动独立的 `_send_loop()`，专门发送 outbox 中的回复。

注意：`start()` 不会立刻加载 Agent 会话或调用模型。通常收到需要 Agent 的授权消息时，`_get_worker()` 才懒加载对应会话。

## 4. `run()`：监督轮询任务的生命周期

`run()` 创建 polling 后台任务 `_poll_loop()`，并创建一个等待致命故障信号的 supervisor task。两者任意一个结束，`run()` 都会认为 Telegram 前端停止，进入 `finally` 并调用 `aclose()`。

这里的后台任务不是随意丢出去的“fire-and-forget”：Application 保留任务引用、检查异常，并在关闭时等待它们收尾。

## 5. `handle_update()`：先鉴权，再碰 Agent

这是最重要的入口函数。顺序大致是：

### 第一步：串行处理 update

`async with self._handler_lock` 让同一个 Application 不同时处理两条 update，避免 inbox 状态和命令切换互相交错。

### 第二步：只处理需要的消息结构

它只继续处理具有合适 `message` 结构的 update；其他类型直接忽略。

### 第三步：检查授权身份

在查找 Store/Worker、写本地消息记录或反馈给发送者之前，先检查：

- `from.id == settings.user_id`
- `from.is_bot is False`
- `chat.id == settings.chat_id`
- `chat.type == "private"`
- `message_id` 是正整数
- `date` 是整数，且不早于本次启动时间

不符合就直接忽略。这里使用平台的数字身份，不用可改的 username 或显示名授权。群聊、其他人和旧消息都不能触发 Agent。

### 第四步：解析命令并登记输入

`_action()` 解析纯文本及 `/help`、`/status`、`/cancel`、`/new`。发给其他 Bot 的 `@BotUsername` 命令会被忽略；不支持的命令或附件不会透传给 Tau CLI。

鉴权通过后，`state.claim(message_id, action, body)` 会先持久登记消息身份和摘要：

- 完全相同的消息再次出现：返回 `False`，不重复处理。
- 相同 message ID 对应不同正文/动作：视为冲突，拒绝继续。

这解决 Telegram 重复投递导致重复执行的问题。

### 第五步：命令或普通请求分流

- `/help`：写入帮助回复，不调用 Agent。
- `/status`：读取当前 Worker/outbox 状态，不调用模型。
- `/cancel`：创建带身份的 cancel request，交给 Worker 的控制路径。
- `/new`：先关闭旧 Worker 并等待 watcher，然后新建会话；旧会话历史保留。
- 普通文本：提交 `AgentRequest` 给 Worker。
- 附件、不支持的消息和命令参数：说明暂不支持，不自动读取或执行附件。

`/cancel` 只取消当前活动请求，不清空等待队列。`/new` 是会话切换，不是删除历史。

### 第六步：提交 Worker 并异步等待结果

对 prompt：

1. `_get_worker()` 获取或创建该聊天的 Agent/Worker。
2. 构造 `RequestIdentity` 和 `AgentRequest`。
3. `worker.submit()` 返回 `Submission`。
4. 若请求被接纳，写入“已接收/正在排队”的 ack，然后创建 `_watch()` task。
5. `handle_update()` 不等待模型跑完，poller 可以继续读下一条消息，所以后续 `/cancel` 有机会被处理。

`_watch()` 负责等 `ticket.wait()`，将 `RequestOutcome` 映射成安全回复，再调用 `state.finish()` 把回复写入 outbox。它不会重新调用模型。

### 背压

Application 会观察 outbox 待发送数量和当前 watcher 数。积压太高时，普通请求会被拒绝并给出提示；`/cancel` 和 `/new` 控制路径仍被保留。这个保护避免新工作无限堆积，但不是高吞吐队列或严格事务系统。

## 6. `_poll_loop()`：收 update 和确认 offset

poller 通过 `get_updates(offset=..., timeout=...)` long polling。

- 新进程从 `offset=None` 开始，不机械复用很久以前的游标。
- 收到 update 后先完整调用 `handle_update()`。
- 处理完成后才令 `offset = update_id + 1`；下一次 API 请求才会确认此前的 update。
- 可恢复的网络/服务错误会退避重试；明确的配置或 polling 冲突错误会停止，而不是无限循环。

平台的 `update_id` 是 polling 确认游标；`message_id` 是聊天消息身份，供业务去重。它们不是同一个 ID。

## 7. `_send_loop()`：只发送，不重跑 Agent

sender 不直接拿模型结果临时发送，而是先从 `TelegramState` 的 outbox 取任务：

```text
state.take() 先写 sending
    ↓
client.send_message()
    ├─ 成功：state.sent() 记录 Telegram message ID
    ├─ 明确 429 限流：按 retry_after 和尝试次数策略重试
    └─ 其他失败：state.failed()，记录是否可能已送达
```

如果请求超时或服务器返回不确定错误，Telegram 可能已经收到了；程序会保守地标记未确认，不自动重发这一段，也不重跑模型/工具。只有明确的 429 限流拒绝才可有限重试。

## 8. 关闭流程 `aclose()`

关闭时：

1. 立即设置 `_closing`，停止接纳新 update。
2. 创建独立的 `_close()` task，并用 `shield` 等它完成。
3. 取消 poller 并等待结束。
4. 关闭 Worker，取消活动请求、处理未运行请求并等待清理。
5. 等所有 `_watch()` task 收尾。
6. 取消 sender；若它正处于发送中，将该段记为不确定失败。

即使调用 `aclose()` 的协程被重复取消，关闭 task 仍会继续；清理完成后再把取消信号抛回调用者。

---

# 二、`telegram_client.py`：Telegram HTTP API 适配层

文件：`src/tau_personal/channels/telegram/client.py`

## 1. 它为什么单独存在

TelegramApplication 只需要一个小接口：检查 Bot、看 webhook、收 update、发文本。它不需要知道 URL 怎么拼、HTTP 状态码怎么判断、Telegram JSON 怎么解析。

`TelegramAPI` Protocol 在 `telegram_app.py` 定义；`TelegramClient` 实现这份接口。测试可以注入 Fake Client，不碰真实网络。

## 2. Token 和数字字段校验

- `validate_token()` 检查 Bot Token 的基本形状，并从 Token 的数字前缀解析 Bot ID。
- `positive_int()` 只接受真正的正整数，不接受 `True` 这种虽然在 Python 中是 `int` 子类的值。
- `get_me()` 调用 API 后核对 Bot ID、`is_bot` 和 username，避免响应与预期 Token 身份不匹配。

Token 会出现在 Bot API URL 中，所以 `TelegramError` 不保存完整请求 URL，也不把服务器原始错误文本直接暴露给用户。CLI 还会降低 HTTPX/httpcore 的请求日志等级，避免 URL 被 INFO 日志打印。

## 3. 主要 API 方法

### `get_me()`

调用 Telegram `getMe`，校验返回的 Bot 信息，最终返回 `BotIdentity(id, username)`。

### `webhook_active()`

调用 `getWebhookInfo`。URL 非空表示 webhook 已配置；应用选择 long polling，因此会拒绝同时启动，但不会自动删除 webhook。

### `get_updates()`

调用 `getUpdates`，使用指定 `offset` 和 long-poll timeout，并限制每批 update 数量、请求的 update 类型。返回值会先做基本形状检查。

### `send_message()`

只发送纯文本：检查 chat ID 为正整数、消息不为空、长度在 Telegram API 范围内；关闭链接预览；成功时返回 Telegram 的 message ID。

### `split_message()`

较长回复由此切成多段。它按 UTF-16 code unit 计算长度，而不是 Python `len()` 的 Unicode 字符数，因为 emoji 等字符在 UTF-16 中可能占两个单位。总段数有限，过长时最后一段附加“已截断、完整结果在本地历史”的提示。

## 4. `_call()`：统一的 HTTP 边界

所有 API 方法最终都调用 `_call()`：

1. 创建/复用 HTTPX async client。
2. POST 到 Bot API 方法 URL；禁止跟随重定向，避免带 Token 的 URL 被转发。
3. 把网络异常、非 JSON 响应、Telegram `ok=false`、HTTP 错误统一转换成 `TelegramError`。
4. 对 429 提取合法的 `retry_after`。
5. 根据错误码记录结果是否可能不确定，但不保留敏感服务器描述。

`TelegramClient` 只有在自己创建 HTTP client 时才负责关闭它；若调用方注入 client，则它是借用资源。CLI 用 `AsyncExitStack` 管理整体资源关闭。

---

# 三、`telegram_state.py`：输入登记与发送状态机

文件：`src/tau_personal/channels/telegram/state.py`

## 1. 它保存什么

`TelegramState` 用 Tau 的 `SessionStorage`、`CustomEntry` 和 JSONL 能力，保存 Telegram 前端自己的状态：

- 哪条平台消息已经登记/接纳/完成。
- 哪些回复待发、正在发送、已发送、可重试或失败。
- 每个发送分段的游标、Telegram message ID 和不确定性。

它不保存完整 Agent 对话，也不执行模型或网络请求。Agent 对话在 G2 SessionJournal；Agent 请求去重/执行阶段在 G3 RequestLedger；TelegramState 管的是平台输入和回复送达状态。

## 2. 文件头与身份绑定

`TelegramState.load()` 接收 `bot_id`、`user_id`、`chat_id`，并将它们和版本号写在日志第一条。

加载时：

- ID 必须为正整数。
- 新文件会创建绑定记录。
- 已存在但为空的 JSONL 文件会被拒绝，不会悄悄当成新状态覆盖。
- 已有日志必须是 `tau.personal.telegram` 命名空间下的一条线性记录链，ID 不重复、parent 顺序连续。
- 文件头必须严格匹配当前 Bot/owner/chat。换 Bot 或授权对象时拒绝复用旧状态。
- 后续事件由 Pydantic `TypeAdapter` 严格校验。

任何损坏或不匹配都会转成 `SessionPersistenceError`，保留现场供检查。

## 3. 输入状态机

```text
第一次收到消息
  → claimed
  → admitted（仅 Agent 请求接纳时）
  → completed
```

- `_Claim`：保存 message ID、动作和正文摘要。
- `_Admitted`：表示 Agent 请求已接纳。
- `_Finished`：表示这个平台输入有了最终处理结论；不等同于“模型成功”或“回复已送达”。

`claim()` 用 `message_id` 查重。内容和动作相同的重复消息不会再处理；同 ID 却对应不同正文/动作会报冲突。

`admit()` 把 ack outbox 记录和 admitted 事件放进同一个 batch。`finish()` 也会把 final 回复排队事件和输入完成事件放进同一 batch，避免只存了其中一半。

## 4. 回复 outbox 状态机

每条回复有一个 key，例如 `<message_id>:ack` 或 `<message_id>:final`，长回复拆成多个 chunk：

```text
pending → sending → sent（所有 chunk 完成）
                  ├→ pending（允许重试）
                  └→ failed（记录是否不确定）
```

`_Delivery` 保存：chunks、当前 index、phase、尝试次数、uncertain 标志和已确认的 Telegram message IDs。

### `take()` 为什么先写 `sending`

`take()` 找到 pending chunk 后，会先把 `sending` 持久化，再把 `SendAttempt` 返回给 sender。这样如果进程在网络请求期间崩溃，重启就知道这一段可能已经发出，不能假设“肯定没发”。

### `sent()`、`retry()`、`failed()`

- `sent()`：记录服务器返回的 message ID，推进 chunk index；若还有下一段，就回到 pending，否则整条 delivery 变 sent。
- `retry()`：只用于确认可安全重试的情况，把当前 chunk 从 sending 退回 pending。
- `failed(uncertain=...)`：标记失败，并保留远端是否可能已收到的信息。

启动恢复时，所有仍处在 `sending` 的 chunk 会变成 `failed(uncertain=True)`，不会自动重发。未完成的输入则被完成为“中断，未自动重跑”的安全提示。

## 5. `_apply()` 和 `_write()`：先验证，再提交

`_apply(event, inputs, deliveries)` 是状态机的转移规则：

- 不允许重复 claim。
- 不允许跳过 claimed 直接 admitted。
- finished 是否含回复必须和 final outbox 是否存在一致。
- outbox key 必须属于一条已登记且未完成的输入，不能重复。
- chunk 必须非空、长度有效。
- sending 必须从 pending 开始；sent/retry/failed 必须对应当前 sending chunk，index 不能跳跃。

`_write()` 会先深拷贝当前状态，在副本上应用事件、构造 Tau `CustomEntry`，再尝试写入存储。只有确认写入后，才用新副本替换当前内存状态，并 `changed.set()` 唤醒 sender。

这样可以避免“磁盘写失败了，但内存已经先认为成功”的状态分叉。存储写入报错时还会重新读取，确认是不是“数据已提交但 ACK 丢失”；无法确认就报错，不猜测。

## 6. `changed` 是什么

`changed` 是 `asyncio.Event`，只表示“状态可能变了”：

- `_write()` 提交状态后调用 `changed.set()`。
- sender 调用 `take()` 发现没有待发消息时调用 `changed.clear()`，然后 `await changed.wait()`。

它不是消息队列；具体待发数据保存在 `_deliveries` 里。Event 只是叫醒 sender，避免它不断轮询。

---

# 四、把三个文件放在一起看

## 成功路径

```text
1. client.get_updates() 收到一批 update
2. app.handle_update() 先鉴权
3. state.claim() 登记输入并防重
4. app 把 prompt 交给 Worker；Worker 交给 PersonalAgent/Harness
5. SessionJournal 保存完整的用户/助手/工具消息
6. Worker Ticket 返回 outcome
7. app._watch() 调 state.finish()，本地持久化最终回复
8. sender 调 state.take()，先记 sending
9. client.send_message() 发给 Telegram
10. state.sent() 记录 Telegram message ID
```

## 重复 update

```text
同一 message_id + 同一 action/text
  → TelegramState.claim() 返回 False
  → app 不再次提交 Worker，不重复运行模型/工具
```

## 未授权消息

```text
user/chat/type 不匹配
  → handle_update() 直接返回
  → 不查 Store/Worker，不写输入 claim，不调用模型，也不回复陌生人
```

## Agent 完成，但发送时网络超时

```text
Agent 结果已保存到 outbox
  → state.take() 记录 sending
  → Telegram 请求超时，远端是否收到不确定
  → state.failed(uncertain=True)
  → 不重新运行 Agent，也不自动重发不确定分段
```

这是一个有意保守的设计：宁可要求人工检查，也不把一次可能已发生的外部动作悄悄执行两遍。

---

# 五、不要混淆的三份日志

| 日志 | 负责回答的问题 | 主要内容 |
| --- | --- | --- |
| Telegram state | 平台输入/回复送达到哪一步？ | claim、admitted、outbox、sending/sent/failed |
| G3 RequestLedger | Agent 请求接收/执行到哪一步？ | accepted、started、finished、dedupe identity |
| G2 SessionJournal | 模型上下文和对话历史是什么？ | 用户、助手、工具结果等 Tau SessionEntry |

它们分开，是因为“收到消息”“执行模型/工具”“Telegram 收到回复”是不同生命周期。日志存在不代表远端已收到；任务 interrupted 不代表工具副作用没发生；发送失败也不能通过重新跑 Agent 来修复。

# 六、当前实现的边界

- 只处理显式配置的本人数字 user ID 和私聊 chat ID，不支持群聊。
- 使用 long polling，不自动关闭已有 webhook。
- 暂不接收附件或非纯文本内容。
- 没有跨机器分布式锁；本地 runtime lock 只能协调遵守同一数据目录锁的本机进程。
- `cwd` 不是沙箱，`read/write/edit/bash` 以宿主用户权限运行。
- Agent 生成成功、outbox 保存成功、Telegram 确认发送成功是三个不同结果。
- 不提供 exactly-once；对结果不明的网络发送不自动重发。
- 真实 Telegram/Provider 联调不能由 Fake Client 或 HTTP Mock 测试替代。

# 七、建议怎么读源码和测试

建议顺序：

1. `telegram_app.py`：先读 `start()`、`handle_update()`，知道入口和鉴权顺序。
2. `telegram_state.py`：读 `claim()`、`admit()`、`finish()`、`take()`、`_apply()`，理解两套状态机。
3. `telegram_client.py`：读 `get_updates()`、`send_message()`、`_call()`，理解 HTTP 边界和错误。
4. 回到 `telegram_app.py`：读 `_poll_loop()`、`_watch()`、`_send_loop()`、`aclose()`，串起 asyncio 生命周期。

对应测试：

- `tests/test_telegram_app.py`：鉴权、重复消息、命令、取消、新会话、轮询、outbox 失败和端到端 mock。
- `tests/test_telegram_client.py`：API 请求、Token 错误、HTTP 错误、消息切分和敏感信息边界。
- `tests/test_telegram_state.py`：状态迁移、去重、重启恢复、发送不确定性和损坏状态拒绝。

测试使用 Fake Client、Fake Provider 或 HTTP Mock；它们能验证本地逻辑，但不代表已用真实 Telegram Bot 或真实模型账号联调。
