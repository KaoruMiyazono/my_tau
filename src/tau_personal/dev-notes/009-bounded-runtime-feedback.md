# S9 — 有界运行反馈与 native 迭代器收尾

## 开始前计划

让用户能区分排队、开始、模型/工具阶段和最终结果；只消费 native public events。进度不带正文/参数/路径/思考，不改变模型请求，不让发送失败变成重新执行，也不能在完成或重启后回放“正在执行”的旧提示。

## 实现与边界

- runtime/progress.py 用枚举与不可变 Progress，只提取 MessageStart(Assistant)、ToolExecutionStart、错误 ToolExecutionEnd、CompactionStart、AutoRetryStart。其他事件/思考/增量文本不转发。
- 四个 builtin 工具名映射固定标签，其他名称统一成“其他工具”，不回显任意扩展名或工具 ID。error 只是警告，仍以 native 最终结果为准。
- Worker 在 started 持久化后记录开始；每请求相同阶段+工具去重，最多 8 条 progress。`/status` 的最新阶段持续更新，即使已达到推送上限。
- 全部 progress 走已有 SQLite/outbox，发送独立于 Agent；最终回复标明请求号和处理完成/未正常完成。不增加模型摘要/计时轮询或私有 session API。
- complete 的既有事务同时作废尚未发送的 progress，再排最终回复；recover 也作废旧 pending progress，避免重启后重新展示活跃。新 outbox 状态 `obsolete` 表示有意不发送，不算网络失败；sending 仍 uncertain 且绝不自动重发。
- SQLite 字段/Agent 历史不变，但渠道状态语义新增 obsolete；不做无条件旧 sender 兼容声明。初版没有 progress，不需要历史数据迁移。
- Host 的 native prompt 是 async generator（上游注解为 AsyncIterator），用 public aclose/aclosing 显式收尾。进度写库失败抛 SafeFailure(STATE)，关闭 native 迭代器后停止 owner，不让回调异常把工具留在后台。
- 快任务可以只有 ACK/最终消息：不会为了显示进度延迟结果。已开始仅是最近确认的阶段，不承诺 API 已发送、目标成功或没有费用；native 还有未暴露给这个事件流的内部调用。

## 验证

新增 **12 项**，内部累计 **100 passed**（`-W error`）：

- native 真实 write/read 失败与模型恢复，开始/模型/工具/警告/最终消息贯通；用刻意私密的假 prompt、path、tool args、thinking、vendor id 验证进度不泄漏。
- 任意工具名掩码、枚举限制、去重/硬上限、完成作废、重启 sending 不重发与 pending 作废。
- progress SQLite 故障前 native iterator 清理；当前工具未继续执行，恢复不重放；未知网络投递不额外 generation。
- 已 handled 的 InputHookResult 不误报模型调用；native compact 的进行中状态及不回显摘要。
- 第一次 handled fixture 误用 dict，原生要求 InputHookResult；修正 fixture 后通过，没有改 core 去支持杜撰的返回协议。

联合 native session/extensions/tool-turn + personal **441 passed**。UTC 原 Tau + personal 全量 **2347 passed / 2 skipped**（原有 Windows/PowerShell 条件）。native mypy **125 source files**，personal strict mypy **15 source files**，目标 Ruff/format/diff 与文档/目录边界检查通过。

## 交付范围

S7 目录 `f971bb2`、S8 诊断 `9358607`，本步另行本地提交；全部在 src/tau_personal，Tau 其他目录/pyproject 不变。未推送新分支，未读取真实配置/日志/会话，未启停实际服务或触发付费模型测试。已有 Bot 由用户自行重启加载新代码；实机任务/网络/摘要质量仍需另验收。
