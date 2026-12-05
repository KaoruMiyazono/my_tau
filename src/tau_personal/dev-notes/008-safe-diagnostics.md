# S8 — 小型前端安全诊断，不改 native parser

## 开始前计划

解决空 Token 导致笼统启动失败、模型只反馈“调用失败”的已发生问题。按阶段显示固定原因与合法状态码，不读真实配置或日志，不从异常正文猜根因，不在 Tau 核心重建一套 D1。

## 实现

- runtime/diagnostics.py：固定 Stage/Reason 枚举、不可变 Diagnostic、SafeFailure。只允许已知配置字段、真正整数 HTTP/API；未知字段/原始异常 args 不进格式化输出。
- application/config.py：空值、类型/URL、预算、资源许可、TOML 语法、文件不可读分开；只显示字段名，未知额外键不回显。
- CLI 分别处理 ConfigError/SafeFailure/TelegramError；锁占用与平台不支持分开，真实文件 IO 失败不假装“已被其他进程占用”。AsyncExitStack 保证第二个客户端构造失败也关闭第一个客户端；关闭错误有自己的阶段。
- Telegram client 在已知方法边界标注身份/webhook/polling/delivery，HTTP 和 API code 独立；显式 webhook/legacy/binding 拒绝有固定原因。
- Host/Worker 消费原生 AssistantMessage 中 provider_error 的结构化 status_code、已知 event.error.code，以及 length/aborted stop_reason。最终回复和 /status 给安全诊断；非终结工具错误不在此冒充整个请求失败。
- 模型 404 只能确认接口/资源不存在，提示核对地址/模型 ID，不断言就是模型 ID 错误。native compact 异常失去结构化 HTTP 时保留未知和可能用量。

## 诚实的信息边界

原始 native OpenAI adapter 的一些 transport errors 只保留 attempts 和错误文本。这里禁止读文本猜原因，因此实际 MockTransport ReadTimeout → native error → Worker 测试断言 UNKNOWN，而不是杜撰 NETWORK。直接抛出的类型化 httpx.TransportError、Telegram client 已确认网络异常可以分类。

原生会话/私有诊断日志仍可能有原始内容；本步不是全局 DLP，不重写原历史。诊断只保留在当前内存及既有安全 final outbox，不扩展请求状态库 schema，也不改变 retry / 不明投递不重发策略。

## 验证

- 新增 **26 项**，内部累计 **88 passed**（`-W error`）。覆盖真实 native adapter HTTP403 与网络字段缺失、合法/伪状态码、禁止正文推断、context code、输出截断、空凭证字段、预算/URL、CLI exception args 注入、客户端构造失败清理、关闭阶段、Telegram HTTP200/API403 和 polling409。
- 更新旧文案断言以匹配固定安全类别；未放宽原有拒绝/去重测试。
- personal strict mypy **14 source files**、Ruff/format/diff 通过；完整 native 联合回归在 S9 最终执行。
- 全部模拟配置、临时 SQLite/JSONL、MockTransport；没有真实凭证/日志读取、实际服务启停或付费模型请求。
