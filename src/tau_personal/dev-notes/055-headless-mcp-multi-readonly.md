# 055 — Headless MCP 多服务只读白名单

- Telegram 隔离入口仍只接受非符号链接的 `tau/mcp-headless.json`，开启 `strict_approval`；不发现用户或项目 MCP 配置。允许 1–8 台 lazy 服务，每台 1–16 个精确工具名，总计最多 64 个。原始白名单先验，避免通用解析器跳过坏项后留下半份配置；归一化结果再次核对服务及工具。任何非法服务、配置诊断、Direct Tools、OAuth、非空排除表或超限都拒绝整份配置。
- `mcp({})` 只枚举配置中的 `server/tool`，按服务名排序、每台保持工具配置顺序，不连接 MCP。非空调用须传精确 `server` 和 `tool`，仅可附带 JSON 对象 `args`。跨服务、白名单外和额外字段在连接前拒绝。仍逐次在执行层检查该连接实时握手目录（而非磁盘缓存）的 `readOnlyHint` / `destructiveHint` 和原有审批规则；不会为每次调用重连。注解是服务自报，不是沙箱或真正只读的证明。
- 普通 MCP 不变，隔离模式不增加搜索、描述、显式连接、外部写入、资源、提示词、交互或认证能力；仍只向模型暴露一个 `mcp` 工具。Karo 与编码 Profile 均可配置。

## 离线验收

- 新增 27 项：Mock Telegram + Native + Fake Provider 覆盖 Karo 仅见 `mcp`、两台服务多工具执行和回传、跨服务与越界拒绝、只读标记/破坏性标记/审批及同服务其他工具继续可用；矩阵覆盖非法混合配置、上限、符号链接和边界有效配置。MCP 相关 68 项通过。
- 全量 UTC 离线（根 tests、Personal、MCP）3353 通过、2 跳过（Windows/PowerShell）。Ruff、格式、源码 strict mypy 通过；全目录 strict mypy 与 `ec39426` 对照无新增诊断。

未读取或修改真实配置、凭证、数据库、线上进程，未连接远程 MCP 或调用真实模型，也未推送。
