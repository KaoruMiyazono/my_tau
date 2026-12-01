# D1：脱敏失败诊断与 Git 小步管理

## 1. 本轮目标与 Git 基线

用户授权先保存已有版本，再实现独立的 D1；同时要求后续使用 Git 管理代码。

动手修改 D1 前，已审查并提交此前 G0–G5、配置/目录整理、C1、缓存展示、学习笔记和此前授权的历史文档清理：

- 基线提交：`960db66`，已推送并核对远端 `origin/bot`。
- 私有 `tau-personal.toml`、真实 session、日志及密钥没有加入提交。
- HTTPS 没有可用认证；使用现有 SSH 身份向同一个个人 fork 推送。保留 HTTPS fetch 地址，仓库本地 push 地址改为同库 SSH；没有读取/打印私钥，没有改 main 或创建 PR。
- 原有中文注释、5 处尾随空白及已有 lint/format 问题原样存档，没有在基线提交时偷偷重排。

`AGENTS.md` 也同步了用户要求：开始前审查/保存基线，每个完成切片带测试和 dev-note 单独提交，再核对已确认的远端分支。新目标、强推、PR、部署/发布不因此自动获得授权。

## 2. 实际行为

失败回复现在附带：

```text
请求编号：<64 位本地 SHA-256 编号>
阶段（最近可确认）：模型调用/请求前检查；类别：权限或访问限制；HTTP：403。
```

- 请求编号直接复用 `RequestIdentity.token`；不是 Token、供应商 request ID、Telegram update ID 或随机新编号。重复输入、恢复后的同一请求保持同一编号。
- 阶段包括模型调用/请求前检查、工具执行、状态读取/保存、Telegram 发送和请求调度。
- 固定分类覆盖认证、权限、限流、上下文、输出上限、网络、上游 HTTP、存储、工具、超时、取消、执行不确定、未运行和未知。
- `/status` 显示本进程最近执行/前端诊断，以及可恢复的最近投递失败引用；不为查询打开未加载会话或调用模型。
- 工具返回错误不自动变成任务失败。若后续模型成功回答，成功状态和回答不变；只读诊断标注工具错误可能恢复。
- 消息发送诊断区分接收确认/最终回复及分段，强调**投递状态不代表任务执行结果**。未知送达结果不自动重发。
- 致命投递错误导致前端退出时，CLI 也能输出这组安全字段；本轮不替所有启动/轮询错误虚构业务请求编号。

“最近可确认阶段”来自当前任务事件，不是完整 tracing。比如工具之后等待模型、但模型还没产生事件时，普通未知异常可能只能指出最近的工具阶段；不会把它冒称已确定的根因。类型化的存储/预算异常和结构化模型错误优先采用明确阶段。

## 3. 修改位置与数据流

```text
OpenAI-compatible HTTP / Responses stream
  → tau_ai：仅把已知结构化上下文错误码、网络异常归一化
  → provider-neutral AssistantMessage.diagnostics
  → ConversationWorker：跟踪当前任务事件，产生 RequestDiagnostic
  → RequestOutcome.diagnostic（内存字段）
  → Telegram _watch：原有安全失败提示 + 诊断
  → 原有 TelegramState.finish：与最终回复一起进入 outbox

Telegram transport error
  → TelegramError 的安全 code / network 标记 / uncertain
  → sender：沿用原有重试和失败状态迁移
  → /status 或 CLI 的安全诊断
```

| 文件 | 改动 |
| --- | --- |
| `src/tau_personal/runtime/diagnostics.py` | 不可变诊断对象、枚举白名单、状态码校验、固定文本、已保存状态的保守恢复 |
| `runtime/requests.py` | `RequestOutcome` 增加可选内存 `diagnostic`，不改变落盘格式 |
| `runtime/worker.py` | 根据事件记录最近阶段、分类终结错误、保留非终结工具错误、重复结果不再执行 |
| `channels/telegram/app.py` | 失败回复与 `/status` 关联、前端/投递错误包装、避免把旧发送错误错配给后来的轮询失败 |
| `channels/telegram/client.py` | 传输异常增加固定 `network` 标记，不暴露 URL/服务端描述 |
| `channels/telegram/state.py` | 从既有失败行读取不可变的投递引用，不新增持久事件 |
| `application/cli.py` | 识别已验证的诊断异常包装，不打印原始异常链 |
| `src/tau_ai/openai_compatible.py` | 归一化已知错误码/网络元数据；不改变请求、usage、重试或工具执行算法 |

## 4. 分类与隐私边界

- HTTP 码只接受结构化的 100–599 整数，不接受 bool、字符串或正文中的数字。Telegram API 的 `error_code` 单列显示，不能冒称实际 HTTP 状态；例如 HTTP 200 + API 403 仍如实分别展示。
- 401 → 认证；403 → 权限/访问限制；429 → 限流；其他 HTTP 错误先归为上游异常，不从 400/413/500 盲猜上下文。
- 仅识别结构化 `error.code` 的 `context_length_exceeded` / `context_window_exceeded`；适配器先归一化，前端不解析原始 SSE。
- `stop_reason=length` → 输出上限/截断，不把私密的部分回答当完整回复转发。
- 没有足够证据就显示未知，不用错误正文、URL、异常 `str()`、工具参数/结果、思考内容或模型名称拼诊断。
- HTTP 详情与事件阶段不是精确计费记录，也不保证解释供应商所有错误类型；其他适配器未归一化的信息保守未知。

**这不是全局日志脱敏或 DLP。**私有 session 原本就可能保存用户正文、工具结果、供应商错误消息/诊断；本轮没有清洗、重写这些权威记录，也没有扩大原始错误日志采集。保证的是新增诊断、错误反馈、状态和 CLI 安全包装不复制这些原文；成功的模型回答仍按原路径交付。

## 5. 持久化与恢复：刻意不改账本版本

现有请求账本严格校验字段。直接加 `diagnostic` 到 finished 行，会导致旧版本不能恢复。D1 不为小型可观测性需求引入迁移或独立日志：

- 请求账本仍是原 v1 accepted/started/finished + status，身份、摘要、提交核对、去重语义不变。
- 新的安全失败诊断通过原 outbox 文本保存；其提交/送达规则与普通最终回复相同。不是仅存在屏幕上，也不是新增原始错误日志。
- 重启后的 Worker 重复请求只能恢复已有 outcome 状态与同一编号；**不能凭空重建原 HTTP 码、精确阶段或工具详情**。
- `/status` 的执行/前端最近诊断明确标记“本进程”；重启不扫描私有 session 猜测对应关系。已有安全失败回复保留在 outbox/聊天历史，但不自动重发。
- 旧投递失败行能恢复消息身份、ack/final、分段与 uncertain；因为旧格式不存 HTTP 码，重启后的发送诊断显示“HTTP 未报告/不可确认”，不伪造原码。
- 对账本提交不确定，仍关闭接纳并保留 `interrupted/not_run` 等原状态；不会为了显示“存储错误”就掩盖工具可能已执行的事实。
- 如果 outbox 本身不能提交，不能声称诊断已保存或发出；使用安全的 CLI/监督异常反馈并停止不安全流程。

## 6. 明确没做

没有更换 Provider、修改真实配置、启动 Bot、连接真实模型/Telegram、重放用户任务、改变 Host 工具权限、实现 compaction 或长期记忆。CLI 的模型 `max_retries=0` 和 Telegram 明确 429 的最多三次尝试保持原样；诊断不触发新的重试、备用地址或自动恢复执行。

## 7. 离线验证与阅读顺序

```bash
uv run pytest -W error tests/test_personal_diagnostics.py
```

42 个新增场景覆盖：401/403/429、结构化超窗码与正文假提示、输出截断、真实适配器网络错误、非法诊断字段、session 存储失败、账本 started/finished 提交失败、工具错误后恢复、工具阶段超时、重复/重启编号、outbox 失败的 CLI 反馈、发送结果未知、429 原重试上限、致命 403 与后续 polling 409 不误关联，以及 Telegram HTTP/API 两种状态码不混淆。

所有网络对端都是 HTTP MockTransport 或 Telegram fake；文件/工具效果只在测试临时目录，不是实机服务验收。

本轮最终验证：相关回归 `314 passed`（`-W error`）；全量 `TZ=UTC uv run pytest` 为 `2572 passed, 2 skipped`（Windows 专属测试）；mypy 检查 146 个源文件通过。改动代码的 Ruff 检查、可独立检查文件的格式检查、Markdown 链接/围栏和本轮 diff 空白检查通过。原有注释的 E501/整文件格式基线不属于本轮修复范围。

建议先读 `runtime/diagnostics.py`，再读 Worker 的 `_execute/_observe/_finish`，最后看 Telegram 的 `_watch/_diagnostic_status/_send_loop` 和对应测试。下一步 C2 仍需单独确认持久化、模型投影和恢复设计，不能以 D1 已完成为由直接自动压缩。
