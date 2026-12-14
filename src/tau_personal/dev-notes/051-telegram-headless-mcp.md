# 051 — Telegram 显式只读 MCP

## 范围与装配

从本地 `extention` 的 `2d9cb43` 导入 `extensions/tau_mcp/`，同步 `mcp` 可选依赖并用本地缓存更新 lock。没有导入 Subagents。通过现有 `[resources].extension_paths` 装入 `src/tau_personal/extensions/mcp_tools.py`；没有修改 Host、Worker、Telegram 平台存储或原生核心。默认关闭，仍由原生 CodingSession 管理会话历史。

Personal 入口只从 `<runtime.data_dir>/tau/mcp-headless.json` 读取一个独立 profile。缺失、无效或非单服务配置不能触发调用，不回退到常规用户/项目发现。仅接受一台 lazy 服务和一个精确 `includeTools` 工具；每次调用检查当前连接握手获得的元数据，而不是磁盘缓存，须标注只读且未标注破坏性。调用经过已有审批门禁：缺策略默认为 `all`，无 UI 的需审批调用拒绝。配置和样例见 Personal README。工具语义仍由受信服务器负责，注解不是沙箱。

Personal 入口不注册 MCP 管理命令或 Direct Tools，不开启 OAuth、不暴露工作区 Roots、不发现 Prompts/Resources，Elicitation 仍无交互。stdio 不继承完整 Bot 环境。工具调用只接收精确工具名和 JSON 对象参数；错误用固定文本回报，不自动重试结果不明的调用。模型可通过 `mcp({})` 查看该 profile 的配置名称。工具输出仍可能外发、持久化或写入临时文件，不承诺保密隔离。

实际 SDK 的 AnyIO transport/session 上下文必须在同一任务内打开和关闭；Telegram 的工具与停机在不同任务里，因此为真实 SDK 连接加独立生命周期任务。取消连接时清理未交接的连接栈。不改原生会话生命周期。

## 离线验证

- Fake Provider + Mock Telegram + fake MCP 覆盖默认关闭、成功回传真实工具结果、显式/默认/非法审批策略、可写或未列入工具拒绝、拒绝其他 MCP 模式、忽略项目/用户发现、连接中取消与同任务释放；另外以本地合成 stdio peer 验证真实 MCP SDK 2.3.0。
- 扩展原测试 30 项与新增 11 项一起通过；`TZ=UTC PYTHONPATH=src uv run --offline --locked --extra mcp pytest -q tests src/tau_personal/tests extensions/tau_mcp/tests`：3400 passed，2 skipped（Windows/PowerShell）。
- Ruff/format、Personal 源码 strict mypy、原生 mypy 通过。包含原有 Personal 测试的 strict mypy 仍有 2368 个既有诊断；与原基线对比诊断完全一致。

没有连接远程 MCP、调用真实模型、修改私有配置、启停 Bot 或推送。首版不交付交互式审批或授权流程；不把合成 stdio 测试当作真实服务验收。
