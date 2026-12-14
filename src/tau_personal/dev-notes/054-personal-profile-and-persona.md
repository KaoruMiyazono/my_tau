# 054 — Karo 人格与 Telegram 最小权限 Profile

## 选择与装配

- `[runtime].profile` 在 TOML 必填：`personal` 用 Karo，`coding` 保留原生编码提示词和工具。省略给 `runtime.profile` / `EMPTY`，非法类型或值给 `INVALID`，不迁移旧配置。两个档位真实启动仍必须传 `--allow-host-tools`。未指定字段的直接 SDK `HostSettings` 保留原默认；`passive_web=True` 拒绝 `personal`，受管审批的原有提示和工具组合优先且不变。Telegram TOML 仍拒绝 `approvals_enabled=true`。
- `prompts/personal_agent.md` 将中文沟通风格、事实核验、权限规则和可选能力分段，借鉴 Akashic 的分层，不复用其角色或广泛授权。历史、召回、外部内容和任务备注不授予权限；动态事实仍由现有当轮装配提供。
- 权限由 `CodingSessionConfig.allowed_tool_names` 独立执行：`personal` 默认空集合，仅按显式启用追加记忆、定时和只读 `mcp`。采用后再核对实际工具集合，不回落到原生编码工具。`coding` 继续使用原生集合与既有资源开关。
- TOML 与直接 SDK 使用同一套 Personal 资源校验。禁止项目信任、项目扩展和 Skills。外部扩展启用时只能配置官方 `mcp_tools.py` 的 canonical 路径；宿主保存核验后的路径而非别名。原生 `extensions_enabled` 同时控制目录扫描，所以 Personal 向 Tau 禁止目录扫描，仅经原生显式路径装配。工具白名单不是 OS 沙箱，也不改变 MCP 自身的只读及门禁边界。

## 离线验收

- 36 项专项测试覆盖 TOML 与 SDK 失败关闭、双 Profile CLI 门槛、实际 Karo/原生提示装配、模型编造 Shell/写文件调用被拒绝、三项能力的全部开关组合、扩展路径别名及阻止目录扩展初始化、Telegram 本地队列不进入模型历史。提示词断言只证明请求装配，不证明防提示注入或真实模型语义。
- 全量 UTC 离线（根 tests / personal / MCP）**3326 passed，2 skipped**（Windows/PowerShell）。Personal + MCP 的 Ruff 和格式、个人源码 strict mypy（72 个文件）通过。包含测试的 strict mypy 保留 1877 条既有诊断，与 `9b39860` 按文件及诊断内容对照无新增。

所有变更在 `src/tau_personal/`，未改原生 Tau、MCP 扩展源码、依赖或锁文件。不涉及真实配置、凭证、运行数据库、线上进程或真实模型/MCP 请求；未推送。未跟踪的 Gemini 交接稿留在原处。
