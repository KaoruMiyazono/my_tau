# 058 — Telegram 本地 `/usage`

基线为已同步的 `3409c02`。`/usage [1-20]` 默认最近 5 个已保存的原生模型请求；一轮 Telegram 输入可以对应多次原生请求。命令走既有本地队列、去重、发送积压与投递规则，不打开 Host、不调用模型、不写原生历史。`/cancel` 不取消本地统计，重启不重读未完成请求。

- 已加载主会话时仅统计该会话；冷启动时通过 `SessionManager` 按当前工作目录及 `legacy_session_visible` 查找最新已索引会话（含可见归档）。不分配会话编号或触碰其他会话的 transcript。
- 索引/JSONL 读取与分析在工作线程；需要取消时 drain 已开始的线程。文件必须是原生项目目录下预期的普通 JSONL，拒绝符号链接、外部路径和超限；上限 16 MiB / 20,000 行。解析或读盘失败只显示固定诊断。使用原生 `entries_from_json_lines`、`SessionState.from_entries(...).entries` 和 `collect_session_usage`，统计已落盘当前分支（包括原生压缩及可计量的摘要请求）。这不是进行中的实时计数或计费单。
- 展示模型步骤、工具频次、压缩、fresh / cached / cache_write / output / reasoning，以及整体和最近一轮的缓存命中率。原生单轮 `hit_rate` 在未上报缓存时也可返回零，因此展示前沿用原生整体的缓存活动判定，区分「未上报/不适用」和实测 `0.0%`。输出只含结构化标识和数值，不含对话、thinking、工具参数/返回值、供应商诊断或路径。记忆辅助用量独立，启用记忆时仅提示 `/memory stats`。

## 离线验收

新增 12 项，覆盖参数、冷启动、可见性、活动分支、压缩/工具/Token 口径、无缓存及正命中、脱敏、坏文件/符号链接/超限、忙时队列、取消、积压和重启。全量 UTC 离线 **3372 通过、2 跳过**（Windows/PowerShell）；Ruff、格式和源码 strict mypy 通过。包含测试的 strict mypy 保留 1877 条既有诊断，无新增。

仅改 `src/tau_personal/`；未读取或修改真实配置、凭证、运行库或线上进程，也未调用真实模型或推送。Gemini 交接稿仍未跟踪。
