# G5：四工具真实执行验收与实机交付清单

## 1. 状态与本轮范围

**离线四工具端到端验收已完成；真实 Telegram/模型验收尚未完成。G5 不整体打勾。**

本轮新增 [`tests/test_personal_delivery.py`](../tests/test_personal_delivery.py)，不改生产代码、不新增依赖，不改变 G1–G4 的公开接口。现有源码学习注释与 `learn/` 内容保持原样。

当前进程没有配置 `TAU_PERSONAL_*` 变量。本轮没有搜寻 Tau 旧凭证、连接真实 Bot/模型、部署、commit 或 push。没有凭证不妨碍先验证本地执行链，但不能据此声称真实用户已经能用。

推荐使用 [单文件配置](bot-config-file.md) 填值启动；配置与协议背景见 [G4 指南](bot-g4-telegram.md)，读代码的路线见 [G4 学习文档](bot-g4-learning-guide.md)。

## 2. G5 比 G4 多验证了什么

G4 已有 Harness 单独执行四工具的测试，也有真实 HTTP 适配器的纯文本回复测试。这些各自成立，不自动证明组合后工具执行、持久化与平台回复仍正确。

G5 把它们接到同一条链上：

```text
Mock Telegram HTTP getUpdates
  → 真实 TelegramClient
  → 真实 TelegramApplication / TelegramState
  → 真实 ConversationWorker / RequestLedger
  → 真实 PersonalAgent / AgentHarness / Agent loop
  → 真实 OpenAI-compatible SSE 解析（模型 HTTP 响应是脚本化的）
  → 真实 read / write / edit / bash executor
  → 真实 session / inbox / outbox JSONL
  → 真实 sendMessage 适配器
  → Mock Telegram HTTP 响应
```

这里 Fake 的是外部服务响应，不是工具执行器。`write/edit` 确实修改临时文件，`bash` 确实启动进程，`read` 确实读取执行结果。

所有操作都由测试给出固定参数，只访问 pytest 创建的临时根目录；故意越出 cwd 的用例也只访问这个临时根目录内的兄弟文件。没有实际联网请求模型，也没有让不受控模型决定本机命令。

重启用例保持同一个可控时钟，使重复消息仍符合时间过滤条件；这样证明的是持久去重，而不是消息恰好因为“太旧”被忽略。

这仍然**不证明真实模型会正确选工具、API 密钥有效、外网稳定或 Telegram 实际送达**。

## 3. 验收用例与证据

新增 10 项参数化后测试：

| 场景 | 观察到的断言 |
| --- | --- |
| 四工具成功链 | write 创建文件，edit 修改为 `after`，read 返回修改结果，bash 向计数文件追加一次并返回输出 |
| 同进程与重启去重 | 相同消息不新增生成请求，计数文件仍只有 `once`；重复 update 的编号与消息身份分开处理 |
| 会话历史恢复 | 四条工具结果保存进 session；重启后新读取沿用相同 session ID，历史保留为原前缀 |
| 非法 read 参数 | 数字 path 转成工具错误，不把服务弄死 |
| 非法 write 参数 | 非字符串 content 不覆盖现有哨兵文件 |
| 非法 edit 参数 | 缺少必要替换字段不改文件 |
| 非法 bash 参数 | 数字 command 不作为命令执行 |
| edit 匹配失败 | 找不到 oldText 时原文件保留，后续对话仍能读取 |
| bash 非零退出 | exit 17 的结果可见，后续对话正常，不把退出码误当成整个服务崩溃 |
| 身份与 cwd 边界 | 同名陌生发送者不触发模型、会话或写入；本人可通过相对/绝对路径访问 cwd 外的测试文件 |
| 真正的 Shell 取消 | 等实际 Shell 写出 PID 后发送 `/cancel`；收到任务取消反馈时该 PID 已退出，后续命令未写入延迟文件，新请求可继续 |
| 回复 ACK 丢失 | Shell 已追加一次；HTTP 读超时后重启，不重发未知回复，也不重复生成或执行 Shell |

表格的场景数与测试数不一一对应：部分场景在一个测试中连贯验证，参数错误/执行失败则展开为 6 项测试。

### 三个容易误读的结论

1. **Agent 请求成功不等于每条 Shell 命令成功。**现有 Tau bash executor 将非零退出码放入工具结果 `details.exit_code` 与文本状态块，不一定设置 `ToolResultMessage.is_error=True`。验收同时核对结果内容，未为了测试改变上游语义。
2. **去重不等于硬沙箱。**身份门禁阻止陌生人使用；本人授权后的工具仍有宿主用户权限。cwd 只是路径基准，不是权限根。
3. **模拟重启不等于模拟所有崩溃。**本轮重建 Application/Provider/HTTP peers 并复用磁盘，验证恢复路径；不把它描述成断电或分布式调度测试。G3/G4 既有故障注入测试继续保护其他失败窗口。

## 4. 离线复现

从项目根目录：

```bash
uv sync --dev --locked
uv run pytest -v tests/test_personal_delivery.py
uv run pytest -W error tests/test_personal_delivery.py
uv run mypy
```

不需要真实 Token、API key、用户 ID 或 Telegram App。正常测试不读取你的真实 home 配置；不要把 pytest 临时历史当作线上会话提交。

若想从少量断言开始：

```bash
uv run pytest tests/test_personal_delivery.py -k 'four_real_tools'
uv run pytest tests/test_personal_delivery.py -k 'cancel_waits'
uv run pytest tests/test_personal_delivery.py -k 'lost_reply_ack'
```

## 5. 实机前置条件：由用户在自己的环境完成

以下涉及真实服务，**不因本文存在就视为已执行**。

- [ ] 准备专用 Telegram Bot；不与其他程序共用 Token，不存在未处理的 webhook 冲突。
- [ ] 独立确认本人的数字 user ID 与 private chat ID；不自动信任首个发送者。
- [ ] 准备支持工具调用的 OpenAI-compatible 模型、API key、明确 model ID，必要时配置 base URL。
- [ ] 使用可信工作区，最好是独立 OS 用户/隔离环境与学习专用 checkout，避免加载无关秘密。
- [ ] 推荐填写本机私有 `tau-personal.toml` 的 telegram/model 字段，见 [单文件配置](bot-config-file.md)。也可以不传 `--config`、改用下面的环境变量兼容方式；两者不混配。
- [ ] 不把 Token/API key 贴进聊天、命令参数、文档、截图或 Git；程序不自动读 `.env` 或 Tau 原有凭证。
- [ ] 明确接受 read/write/edit/bash 的宿主权限：允许用户、trusted 项目和 prompt 都不能替代操作系统隔离。

若选择环境变量兼容方式，形状示意如下（只是占位说明，不是程序自动读取的 `.env` 文件）：

```text
TAU_PERSONAL_TELEGRAM_TOKEN=<你的 BotFather Token>
TAU_PERSONAL_TELEGRAM_USER_ID=<本人数字 user ID>
TAU_PERSONAL_TELEGRAM_CHAT_ID=<允许的数字 private chat ID>
TAU_PERSONAL_API_KEY=<你选择的模型服务密钥>
TAU_PERSONAL_MODEL=<明确且支持工具调用的模型 ID>
TAU_PERSONAL_BASE_URL=<可选的 OpenAI-compatible HTTPS 地址>
```

先只做离线配置检查：

```bash
uv run tau-personal --config tau-personal.toml --check-config
```

返回“Configuration valid”只代表配置形状与工作目录合格，不能替代下一节的联网验收。

## 6. 实机验收步骤：逐项观察，不批量交给模型自证

在学习专用 checkout 中启动：

```bash
uv run tau-personal --config tau-personal.toml --allow-host-tools
```

等待 `Telegram ready`，再发送新消息。启动前积压不是可靠任务队列；时间过滤使用秒级时间戳，也需本机时钟准确。

### A. 本人可用与只读学习任务

- [ ] 在允许的私聊发送 `/help`、`/status`，得到说明与状态；不要求模型替你诊断密钥。
- [ ] 发送：

  > 请只阅读相关源码，解释 PersonalAgent.run 如何通过 Harness 调用模型、执行工具，以及取消时怎样保存工具中断结果。请给出实际文件和函数，不修改文件。

- [ ] 对照 `agent.py`、`harness.py`、`loop.py` 与 `session.py` 检查回答，不只看回复是否流畅。
- [ ] 在本地私有 session 历史中核对实际工具调用/结果；不公开完整会话或凭证。
- [ ] 若模型不支持工具、返回错误或开始猜测，记为未通过，不以最终“已完成”文字自证。

### B. 四工具受控操作

先由你在本机创建一个空的临时目录，确认绝对路径并记录下来，例如在 Bash 中：

```bash
smoke_dir=$(mktemp -d "${TMPDIR:-/tmp}/tau-personal-smoke.XXXXXX")
printf '%s\n' "$smoke_dir"
```

把实际路径私下用于以下请求，不在公共记录中粘贴个人路径。不要让模型自己挑路径，也不要用真实代码/凭证文件测试 write/edit。

- [ ] 明确要求只在该目录用 `write` 创建 `note.txt`，内容 `before`。
- [ ] 要求用 `edit` 把唯一的 `before` 改成 `after`。
- [ ] 要求用 `read` 读取该文件；你在本机确认文件内容确实为 `after`。
- [ ] 要求只执行无副作用 Shell 检查，例如 `pwd` 与 `printf shell-ok`；核对记录与输出。
- [ ] 要求读取该临时目录中一个不存在的文件，确认有可解释的工具错误；然后再次读取 `note.txt`，验证后续对话仍正常。

提示词中的路径限制不是强制权限控制。需硬隔离时先配置 OS/container，而不是依赖这份 smoke test。

### C. 取消、新会话与恢复

- [ ] 只在可丢弃环境中要求一个可取消的短暂等待（例如 `sleep 30`），观察工具已开始，再发送 `/cancel`。
- [ ] 等“任务已取消”的最终说明，而不只是“已请求取消”；确认旧进程退出后，新文本还能正常响应。
- [ ] 用 `/new` 切换会话；确认新 session ID、旧历史文件保留。不要公开这些日志内容。
- [ ] 先 Ctrl-C 正常停止，确认进程退出后，使用同一数据目录重新启动。
- [ ] 发送一条**新消息**，核对当前会话能恢复；不能用重复粘贴相同正文来证明消息 ID 去重，因为新发消息通常有新 ID。
- [ ] 不假定停机期间的旧消息会自动执行，也不重放未知副作用来补发回复。

不要为验证网络失败而手改 JSONL、删除去重日志，或反复切换数据根目录；本轮的精确故障窗口已由离线测试注入，线上先做低风险观察即可。

### D. 未授权与输出边界

- [ ] 若有你控制的第二个测试账号，向 Bot 发一条无害文本；确认无模型/工具调用、无会话创建或回复。没有测试账号就记“未验证”，不要擅自借用他人账号。
- [ ] 不把 Bot 加到公共群收集数据来“测试权限”。群聊/编辑更新等门禁已有离线覆盖。
- [ ] 核对没有思考流、原始工具事件、服务 traceback、Token URL 暴露到聊天或终端。
- [ ] 用较长、无敏感内容的解释任务观察分段和限长；无法确认完整送达时记录为未确认，不自动重跑工具。

## 7. 怎样记录结果而不泄露秘密

可在本地私有记录中使用这张表，不提交真实日志：

| 场景 | 通过 / 失败 / 未验证 | 证据摘要 | 下一步 |
| --- | --- | --- | --- |
| 私聊与模型工具调用 | 未验证 | 不填真实身份或密钥 | 配置后观察 |
| 源码学习准确性 | 未验证 | 文件/函数名即可 | 人工对照 |
| 四工具与错误后继续 | 未验证 | 文件内容前后差异、错误类别 | 临时目录内执行 |
| 取消与旧进程退出 | 未验证 | 取消完成、进程已退出 | 低风险等待命令 |
| 新会话与重启 | 未验证 | 是否保留旧历史、是否沿用当前路由 | 同数据根目录 |
| 未授权拦截 | 未验证 | 模型/工具调用次数为零 | 仅自己控制的测试账号 |
| 长文本与隐私 | 未验证 | 分段/截断、无秘密泄露 | 无敏感测试内容 |

失败时优先记录安全错误类别与数字码、在哪一步发生、是否可能已有外部副作用。不要直接公开包含 URL、header、私聊或工具输出的原始异常。

## 8. 本轮验证结果与既有问题

- G5 开工前个人 Agent/Telegram 基线：160 项通过。
- 新增端到端测试：10 项通过，且以 `-W error` 通过。
- 当前个人 Agent/Telegram 定向回归：170 项通过；mypy 136 个源码文件通过。
- 新增测试 Ruff/格式通过。全仓原有注释存在 5 处 E501（`requests.py`、`telegram_state.py`），4 个原有文件有格式告警；逐字保留。排除这些基线告警的对应检查通过，不宣称原始全仓 lint 无告警。
- 原生时区全量 pytest：2416 passed、2 skipped、1 failed。失败位于未修改的 `test_tui_tree_labels_filter_timestamps_and_clear`：本地日期为 `2023-11-15`，测试断言 `2023-11-14`；单独执行也失败，`TZ=UTC` 单独执行通过。没有顺手改 TUI 源码或全局时区配置。
- `TZ=UTC uv run pytest` 全量复核：**2417 passed、2 skipped**，退出码 0；两项跳过需要 Windows/PowerShell。UTC 只在该测试进程生效，未掩盖原生时区那次失败或修改系统配置。
- CLI help 与原 `tau --version` 可用；没有执行真实 Bot/模型联调或文档站构建。

**完成标准**：上面的实机核心场景有真实观察与可解释证据，才能整体完成 G5。离线通过不自动触发长期记忆、主动任务或插件平台开发；那些仍需后续明确需求。
