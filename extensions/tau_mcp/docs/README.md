# `tau_mcp` 分章节学习指南

把整套 MCP 扩展拆成 **4 篇短文档**，每篇聚焦 2–3 个源码文件、约 5–10 分钟读完，按顺序读即可完整掌握从启动、缓存、建连到安全审批的全部工程细节。

## 阅读路线图

| 章节 | 文档 | 核心主题 | 对应源码 |
|---|---|---|---|
| **第 1 篇** | [01-bootstrap-and-config.md](01-bootstrap-and-config.md) | 同步 `setup` 与异步 `session_start` 两阶段启动、8 层配置合并、URL 凭证隔离 | `extension.py`、`types.py`、`config.py` |
| **第 2 篇** | [02-cache-and-search.md](02-cache-and-search.md) | `mcp-cache.json` 原子缓存、`config_hash` 边界、离线加权搜索与拼错建议 | `cache.py`、`search.py` |
| **第 3 篇** | [03-connection-and-lifecycle.md](03-connection-and-lifecycle.md) | 单飞锁、`AsyncExitStack` 防僵尸进程、`active_calls` 保护、4 种生命周期与指数退避 | `manager.py`、`lifecycle.py` |
| **第 4 篇** | [04-trust-proxy-and-direct-tools.md](04-trust-proxy-and-direct-tools.md) | 项目信任与 `approveTools` 审批、单代理工具 + Output Guard、`directTools` 与 `/mcp` 命令 | `trust.py`、`proxy_tool.py`、`direct_tools.py`、`commands.py` |

> 想先看全局总览也可以参考上一级的 [LEARN.md](../LEARN.md)。
