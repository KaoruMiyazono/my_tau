# G4：Telegram 私聊入口与保守送达

想从代码学懂本轮改动，可先读 [G4 源码学习指南](bot-g4-learning-guide.md)；本文侧重配置、协议、运行边界与交付记录。后续四工具组合验收与最新全量测试结果见 [G5 实机清单与记录](bot-g5-acceptance.md)。

## 当前状态

已实现可配置启动的 Telegram long-polling CLI、本人私聊鉴权、G3 Worker 接线、命令、输入登记与独立回复 outbox。离线端到端测试通过；**没有使用真实 Bot Token、模型密钥或 Telegram 账号做线上联调**。

新增 `telegram_client.py`、`telegram_state.py`、`telegram_app.py`、`cli.py` 和 `__main__.py`。只使用既有 HTTPX/Pydantic 依赖；未改 Tau 核心、未引入 Telegram SDK、未读取 Tau 原有凭证。

## 官方协议核对

文档入口：[Telegram Bot API](https://core.telegram.org/bots/api)。本轮该网页连接超时，改为阅读 Telegram 官方仓库的实现，而不是声称网页已读或真实服务已验证：

- [telegram-bot-api/Client.cpp](https://github.com/tdlib/telegram-bot-api/blob/master/telegram-bot-api/Client.cpp)：`process_get_me_query`、`process_get_updates_query`、`do_get_updates`、`process_get_webhook_info_query`、`process_send_message_query`。
- [telegram-bot-api/Query.cpp](https://github.com/tdlib/telegram-bot-api/blob/master/telegram-bot-api/Query.cpp)：`ok=false`、`error_code`、`parameters.retry_after`。
- [td/OptionManager.cpp](https://github.com/tdlib/td/blob/master/td/telegram/OptionManager.cpp)：默认文本长度上限 4096。
- [td/MessageContent.cpp](https://github.com/tdlib/td/blob/master/td/telegram/MessageContent.cpp)：Bot 文本长度检查。发送端采用更保守的 UTF-16 单位切分，不把 emoji 的 Python 字符数直接当限制。

此次读取的 Client.cpp 内容 SHA-256 为 `e9f7549116ac31fdfe7a66d49265aa482133c24309aea9aa088c7aa820f27cd6`，Query.cpp 为 `e95be6da237aae8e68915a3bc2b33757b1e1765a27b1914f9909c1e3df33f6a6`。链接指向浮动 master；GitHub commit API 返回 403，未伪造固定提交号。源文件仅存临时目录，没有复制到项目中。

## 怎样在本机启动

**推荐：用一个配置文件填值。**本机 `tau-personal.toml` 已有字段模板（新 checkout 从 `tau-personal.example.toml` 复制并设置 `chmod 600`）；填好后执行：

```bash
uv run tau-personal --config tau-personal.toml --check-config
uv run tau-personal --config tau-personal.toml --allow-host-tools
```

详见 [单文件配置指南](bot-config-file.md)。以下专用环境变量方式仍保留，**不传 `--config` 时使用**；文件模式不混入这些变量。

当前 CLI 面向 **macOS/Linux**，需要 Python 3.12+ 和 `uv`。建议使用专用 OS 用户或隔离环境，以及用于学习的独立 Tau checkout。

1. 在 Telegram 官方 BotFather 中创建自己的 Bot，妥善保存 Token。建议新建 Bot，不与其他程序共享同一个 Token。
2. 独立确认自己的数字 user ID 和私聊 chat ID。不要把第一个给 Bot 发消息的人自动登记为管理员，也不要把 Token 交给查 ID 的第三方机器人。
3. 从安全的终端、凭证管理器或运行环境注入下面的专用变量；程序不加载 `.env`，不回退到 `OPENAI_API_KEY` 或 `~/.tau/`。

| 变量 | 要求 |
| --- | --- |
| `TAU_PERSONAL_TELEGRAM_TOKEN` | BotFather Token，秘密值 |
| `TAU_PERSONAL_TELEGRAM_USER_ID` | 本人的正整数数字 ID，不是 username |
| `TAU_PERSONAL_TELEGRAM_CHAT_ID` | 允许的私聊 chat ID，必须显式填写 |
| `TAU_PERSONAL_API_KEY` | OpenAI-compatible 模型 API 密钥，秘密值 |
| `TAU_PERSONAL_MODEL` | 显式模型 ID，需支持工具调用，不猜默认模型 |
| `TAU_PERSONAL_BASE_URL` | 可选，默认 `https://api.openai.com/v1`；远端 HTTPS 或本机 loopback HTTP，不能带 URL 用户密码/query/fragment |

例如，在 **Bash** 中交互输入，避免把秘密直接写入命令历史：

```bash
read -r -s -p 'Telegram Bot token: ' TAU_PERSONAL_TELEGRAM_TOKEN; echo
read -r -s -p 'Model API key: ' TAU_PERSONAL_API_KEY; echo
read -r -p 'Your numeric Telegram user ID: ' TAU_PERSONAL_TELEGRAM_USER_ID
read -r -p 'Allowed private chat ID: ' TAU_PERSONAL_TELEGRAM_CHAT_ID
read -r -p 'Model ID: ' TAU_PERSONAL_MODEL
export TAU_PERSONAL_TELEGRAM_TOKEN TAU_PERSONAL_API_KEY TAU_PERSONAL_MODEL
export TAU_PERSONAL_TELEGRAM_USER_ID TAU_PERSONAL_TELEGRAM_CHAT_ID
# 若不是 OpenAI，另外设置 TAU_PERSONAL_BASE_URL 为你确认过的服务地址。
```

如果通过官方 `getUpdates` 手工核对 ID，应核对你亲自发出的带唯一标记的私聊消息中的 `from.id` / `chat.id`，只在本机查看，不公开完整更新内容；不要自动信任陌生发送者。该核对步骤不是程序的自动授权功能。

从项目目录运行：

```bash
uv sync --dev --locked
uv run tau-personal --cwd . --check-config
uv run tau-personal --cwd . --allow-host-tools
```

`--check-config` 仅检查配置形状与工作目录，不连网、不写运行状态，也不证明密钥/模型有效。正常启动需 `--allow-host-tools` 明确确认：**read/write/edit/bash 以当前宿主用户权限执行，cwd 不是沙箱**。

等待终端出现 `Telegram ready` 后，在允许的私聊中发送一条新消息，例如“沿真实调用链解释 Tau Harness 如何取消工具执行”。模型和会话的进一步检查按需发生。用 Ctrl-C 停止；清理完成后才关闭 Provider/HTTP 客户端并释放进程锁。

也可用 `uv run python -m tau_personal --cwd . --allow-host-tools`。状态根目录默认 `~/.tau-personal/`，可用 `--data-dir` 显式替换；不要提交该目录或真实会话数据。

若网络需要代理，沿用 Tau HTTP 客户端对 `HTTPS_PROXY` / `ALL_PROXY` 的支持，由你配置本机可用代理。不要在诊断输出中公开带认证信息的代理 URL。

## 命令与权限

- `/start`、`/help`：说明支持的操作，不调用模型，不加载会话。
- `/status`：worker 就绪/执行状态、等待数量、待发及失败/未确认回复数量；后续 [C1](bot-c1-context-budget.md) 已增加当前历史 token 粗估、可选窗口/回复预留与字符保护，不加载未打开的会话，不展示正文、路径、凭证或原始错误。
- `/cancel`：使用 G3 的带身份取消控制，只取消活动请求，不清空等待队列。
- `/new`：关闭旧 worker，取消活动运行，等待清理和旧结果入 outbox；等待请求不迁移到新会话。然后新建 session，旧历史保留，去重日志不换。
- 支持自己的 `@BotUsername` 命令后缀，忽略发给其他 Bot 的命令。
- 其他 slash command 不透传给 Tau coding CLI；附件/caption 不自动读取或执行。群聊、编辑更新、未知用户、错误 chat ID、bot 发送者等不进入 Agent。

鉴权先于 Store/Worker 查找、模型调用、工具及对陌生人的反馈。只匹配 Bot API 给出的数字 ID 与 `chat.type="private"`，不以显示名或 username 授权。启动时可以恢复显式配置的本人 outbox，但不预先加载 coding session。

四工具仍可越出 cwd、读取进程环境并访问网络；启动标志、白名单和 prompt 都不是 OS 沙箱。不要在带无关秘密的账号下运行，也不要把它当成安全执行不可信代码的环境。

## 更新确认与重启语义

- `getMe` 核对 Bot 身份；发现已有 webhook 时拒绝启动，不自动 deleteWebhook 或丢弃更新。
- `getUpdates` 使用 `allowed_updates=["message"]`、每批 20 条、默认 25 秒 long polling。
- 内存 offset 只在 `handle_update` 的接纳/拒绝登记完成后推进，下一次请求才向 Telegram 确认旧 update。忽略的未授权/不支持更新也会被确认，不为其写会话或调用模型。
- 每次进程启动从未指定 offset 开始，不机械复用很久以前的数字游标。业务去重使用 Bot/聊天范围内的 **message_id**，而不是假定 update_id 永远连续。
- 只接纳 `message.date >= 启动整秒` 的新消息；启动前的积压不自动执行。Telegram 时间戳是秒级，同秒边界并非精确时间线，机器时钟也需准确。不要把它当成离线任务队列；请在启动就绪后再发新指令。

每条已授权输入先落盘登记，再执行命令或提交 Worker。完成正文与输入完成标记一起原子提交。重复消息不会再次调用模型、重复取消或再次 `/new`。

若进程在命令登记后、完成前退出，恢复时提示“未自动重跑”，不猜 `/new` 是否已经切换。G3 的未完成请求同样不自动重放。

仍存在有意保守的崩溃窗口：生成可能已在 G2/G3 完成，但回复尚未进入 outbox。重启会提示中断，不保证自动补发这段结果；可以人工查看本地会话历史，不能通过重新执行工具来补发。

## 回复 outbox

```text
~/.tau-personal/
  telegram.lock                  # CLI 非阻塞本机进程锁
  telegram/<bot ID>.jsonl         # 绑定 bot/user/chat 的 inbox + outbox
  routes.jsonl
  sessions/<UUID>.jsonl
  requests/<conversation hash>.jsonl
```

新目录/状态文件按私有权限创建；已有根目录权限不会被擅自改写。状态使用标准 CustomEntry、版本标记和原子 batch，单进程单写者；换所有者会拒绝原绑定，不自动迁移或清空。

回复只消费 G3 的安全文本结果，不回传思考、原始工具输出或异常 traceback。以纯文本发送，不设置 parse_mode，禁用链接预览。按 3500 UTF-16 单位切分，最多 10 段，过长时明确截断提示；完整结果仍在 G2 会话历史中。

每个分段：

1. 保存 `sending`，再请求 Telegram。
2. 成功返回 message ID 后保存 `sent`。
3. 明确的 429 拒绝可按 `retry_after` 重试，总共最多尝试 3 次；正常发送之间也留出间隔。
4. 超时、5xx、协议异常等状态不明，标记失败/未确认，不自动重发；后续段也不继续发送。
5. 重启发现未结算的 `sending`，同样标记未确认，不假装“没收到 ACK 就一定没送达”。已知从未尝试的 pending 回复才继续发送。

普通发送失败不重跑 Agent；outbox 本身无法确认提交时则停用前端，保留状态。`getUpdates` 的网络/服务错误采用退避，401/403/404/409 等明确配置或实例冲突终止，不无限抢占 polling。

发送积压与结果等待较多时会暂停新普通输入；通常先给一条积压提示，随后只登记拒绝，避免提示本身无限堆积。`/cancel`、`/new` 仍可执行，但极端积压下可能省略回复。32 是准入保护阈值，不是所有并发完成结果的严格事务上限；日志和历史索引也仍随使用增长，暂不面向高吞吐。

**生成成功、请求完成、Telegram 送达是三个边界。**不提供 exactly-once 或“每条输入必然有回复”的保证；本轮没有重发未知结果的命令，也没有跨机器执行锁。

## 生命周期和错误可见性

CLI 的锁在客户端创建前取得，直到应用任务、worker、结果 watcher、sender 和 Provider 全部清理后释放。同一 Bot 也不要在其他根目录/机器运行第二个实例，服务器 409 不是分布式执行锁。

前端监督 polling、sender 和 reply watcher；任务异常可见，不留下无人读取的 Task exception。会话 flush 错误仍由 G3 隔离成 `storage_error`，Bot 能给出安全失败说明，存储恢复后新请求可继续。app 状态无法可靠保存则停止，而不是吞异常继续执行。

错误输出仅包含安全类别或 Telegram 数字错误码；禁止直接回传 server description、URL、异常体或 traceback。CLI 降低 HTTPX/httpcore 请求日志级别，避免 Token 出现在 URL 日志中。外部嵌入者也需维护日志边界。

不合作的工具或阻塞磁盘仍可能延长清理，不宣称硬实时停止或回滚副作用。

## 本轮发现并修复的 G3 回归

活动请求被取消、且没有等待请求时，worker 可能清掉关闭唤醒信号，使 `/new` 卡在清理。最小修复是关闭期间不再清掉该信号，并新增回归测试。既有讲解注释未改动。

## 验证与限制

以下是 G4 阶段的验证快照；后续全量测试与四工具端到端验收见 [G5 记录](bot-g5-acceptance.md)。

实际验证：

- G4 前 G1–G3 基线 101 项通过。
- 新增 58 项 Telegram/CLI 测试和 1 项 G3 关闭回归；连同相关 Agent、Session、Provider、HTTP、工具和打包测试共 **583 项通过**。
- 58 项 G4 测试也以 `-W error` 通过，检查未等待 coroutine/资源警告。
- 包括真实 Telegram transport + 真实 OpenAI-compatible SSE 解析器的 HTTP Mock 端到端链路；所有请求均由 MockTransport 截获，无线上调用。
- mypy 通过；新改文件 Ruff/格式检查通过。全仓原有 `requests.py` 长讲解注释仍有 E501/格式告警，已在开工基线确认且逐字保留；排除该文件的其余全仓检查通过，未冒充全仓完全通过。
- wheel 测试验证新模块和 `tau-personal` 入口；真实执行 CLI help/version/离线 check-config smoke test；原 `tau --version` 仍可用。
- 未运行全量 pytest、文档站构建、真实 Telegram 或真实模型联调；未 commit、push 或部署。

复现主要验证：

```bash
uv run pytest tests/test_telegram_client.py tests/test_telegram_state.py tests/test_telegram_app.py tests/test_telegram_cli.py tests/test_personal_worker.py tests/test_personal_agent.py tests/test_personal_sessions.py tests/test_agent_harness.py tests/test_agent_loop.py tests/test_agent_turns.py tests/test_coding_tools.py tests/test_session.py tests/test_tool_history.py tests/test_coding_session.py tests/test_package_metadata.py tests/test_tau_ai.py tests/test_http.py
uv run mypy
uv run tau-personal --help
uv run tau-personal --version
uv run tau --version
git diff --check
```

G5 的离线四工具组合验收已完成；下一步仍需用户在自己的环境配置凭证，按 [G5 实机清单](bot-g5-acceptance.md) 做真实私聊学习任务、工具边界与恢复验证。不能以离线通过代替实际观察。
