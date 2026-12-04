# S3 — Telegram 传输与渠道状态

## 开始前计划

只实现 Tau 不负责的 Telegram HTTP、持久去重与投递状态；验证发送前持久化、丢 ACK、重启、有限 429、Unicode 和身份绑定。不是重建 Agent session journal。

## 实现

- `telegram.py` 固定官方 HTTPS 方法白名单，每次请求强制禁用 redirect（包括借用客户端）。要求 HTTP 2xx + ok=True，校验身份/发送结果，不传播网络异常正文或服务器 description。
- 纯文本，无 Markdown/HTML parse mode，关闭 link previews；3500 UTF-16 units/段，最多十段，显式截断提示。
- `channel_store.py` 使用 SQLite FULL synchronous 的短事务，保存平台请求 digest/status 和 outbox；不保存待执行 prompt 正文，不包含 Agent 消息/摘要格式。
- 先保存 accepted/running 再执行；finish 与最终 outbox 同事务。offset 单调递增。绑定 schema/bot/owner/chat/cwd，拒绝混用状态目录。
- take 在网络前提交 sending。重启 sending → uncertain，同组后续段失败；accepted → not_run，running → interrupted，不重建执行队列。
- 只有明确 429、合法 retry_after（1–60 秒）允许最多三次。延迟记为 not_before，其他消息可继续；不让一条 429 阻塞全部 `/status` 回复。

## 验证

新增 **11 项**：官方客户端、借用资源所有权、redirect/network/API403/429/非 JSON、UTF-16、去重冲突、完成事务、offset、重启未知效果、限流调度和绑定拒绝。内部累计 **22 passed**（`-W error`）；Ruff/format、生产源码 strict mypy、diff 空白通过。

普通测试的 DNS/TCP 被 fixture 禁止；客户端均为 MockTransport，没有真实 Token/网络/模型。重启测试只操作临时 SQLite。

## 边界

数据库只由一个前端进程持有；进程锁将在 S4 提供。SQLite 状态不证明工具 exactly-once，也不替代 native SessionStorage。记录可能增长，没有有界存储承诺。不确定发送不保证用户会收到，不通过重跑模型补偿。
