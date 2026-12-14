# 052 — 剥离腕表产品，保留被动对话 Web SDK

## 范围与兼容

- 移除腕表提示词、只读设备/健康查询、后台采集进程、采集预检和 CLI 开关；`/watch`、`/health` 由已授权 Telegram 入口本地拒绝，不传模型或旧命令参数。含旧 `[collector]`（包括 `enabled=false`）、`runtime.watch_data_root` 或旧 `runtime.system_prompt_file` 的 TOML 会离线拒绝，避免旧只读 profile 无声退回带宿主工具的编码模式。未自动编辑私有配置。
- 唯一在旧版选择健康模板的四个任务前缀（`daily brief`、`每日简报`、`watch patrol`、`腕表巡检`，忽略大小写和前导空白）成为退役标记。新排程拒绝这些旧前缀；到期旧 timer 用现有取消事务标记取消，保留 timer 记录；已入队旧事件在 start_run / Host 之前取消，既没有模型调用，也不通知用户。不增加 schema 或迁移历史。已开始的外部执行、旧会话及已经生成的渠道投递不回滚、不删除。
- 移除 X21 Web 专用工具、健康回调和逐请求健康许可。保留 `PassiveWeb` 的 `chat/sessions/cancel`、原生会话、去重、流式输出和多通道路由，改成无工具的纯对话 SDK。通过不同绑定标识拒绝原健康 Web 命名空间；要求新状态目录，不恢复旧看板会话。无 HTTP 监听器、静态前端或看板实现随本片交付。
- 保留 Memory M1–M5 对敏感健康文本的一般隐私筛选（这不依赖任何腕表实现）；保留定时框架、V3 审批、MCP 和历史开发记录。普通 Telegram 在本切片仍使用原生 Tau 编码人格，通用人格/权限 Profile 单独实施。不改 Tau 核心、依赖或锁文件。

## 离线验收

- 删除腕表专属测试；混合测试继续覆盖本地队列隔离、取消和关机 drain、请求去重、记忆共享/授权、原生事件 Owner 和被动 Web 隔离。新增旧配置、旧命令、旧排程/事件和旧 Web 绑定的拒绝回归。
- `TZ=UTC PYTHONPATH=src uv run --offline --locked --extra mcp pytest -q tests src/tau_personal/tests extensions/tau_mcp/tests`：3293 passed，2 skipped（Windows/PowerShell）。
- Ruff、format、源码 strict mypy（72 个文件）、原生 mypy（125 个文件）、diff 检查通过。包含 personal tests 的 strict mypy 仍有 1877 条既有诊断；按文件和诊断内容与 `03f8306` 对照，忽略行号后无新增。

未读取或修改运行中的 Bot、外部采集器、部署、真实凭证或数据库，未调用真实模型，未推送。
