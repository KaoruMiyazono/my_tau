# 056 — Telegram 隔离 MCP 状态与连接刷新

- Telegram 只接受 `/mcp status`、`/mcp reconnect [服务名]`，支持本 Bot 后缀；其他子命令、换行、多余参数本地拒收，不透传 TUI handler 或 OAuth。复用 `query_worker` 的单 active 与有界 pending，复用平台去重/outbox；不进入原生对话、不调用模型，`/cancel` 只取消 Agent 操作。Worker 本地操作白名单从 `QueryOperation` 派生，No-run/unknown 的重启恢复不重连。
- `mcp_tools.py` 通过 ContextVar 在准备时捕获一代会话的绑定。原生会话启动后才发布 manager；切换/退出撤销引用，等待已开始的刷新收尾，再关闭连接。只查看当前 Telegram 主会话，不会打开旧会话或借用隔离巡检会话。没有 MCP extra 时不在 Personal import 路径加载它，也不执行运维命令。
- `status` 冷启动复用隔离配置校验，只读本地，不建连接。活跃状态只展示配置标识、工具白名单与固定状态。`reconnect` 检查文件仍符合隔离配置且与该会话配置一致，只操作指定服务或稳定排序后的全部；复用 `connect(force_refresh=True)`、每服务锁和 AnyIO 所有者任务。已有连接刷新目录，不破坏正在执行的只读调用；未连接才建连。逐服务限制等待时间，结果用固定标签/目录工具数，不回显端点、凭证、环境或原始异常；不改任何 MCP 配置和工具权限。
- 只改隔离入口的可选生命周期桥接，不改变普通 MCP 或 055 的只读/审批边界。未触碰真实配置、凭证、运行数据库、线上进程，未调用真实模型或远程 MCP。

## 离线验收

新增 7 项覆盖授权入口、命令验证、冷状态与缺少 extra、活跃刷新与失败脱敏、两种 Profile、并行模型/本地队列、会话切换 drain、重启无重连。MCP、Profile 与扩展专项 111 项通过。全量 UTC 离线 3360 通过、2 跳过（Windows/PowerShell）。Ruff、格式、源码 strict mypy 通过；全目录 strict mypy 对照 `d51768c` 无新增。
