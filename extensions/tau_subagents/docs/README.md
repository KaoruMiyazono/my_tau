# `tau_subagents` 分章节学习指南

把整套 Subagents 扩展拆成 **4 篇短文档**，每篇聚焦 1–2 个核心模块、约 5–10 分钟读完，按顺序读即可完整掌握从角色发现、前台并发、后台世代所有权、检查点安全恢复到声明式工作流与 Fleet 侧栏的全部工程细节。

## 阅读路线图

| 章节 | 文档 | 核心主题 | 对应源码 |
|---|---|---|---|
| **第 1 篇** | [01-profiles-and-foreground-delegation.md](01-profiles-and-foreground-delegation.md) | 角色发现与只读防提权、整批前置校验、内存子会话隔离、`Semaphore(2)` + `TaskGroup` 保序返回 | `agents.py`、`extension.py` |
| **第 2 篇** | [02-background-runs-and-ownership.md](02-background-runs-and-ownership.md) | 进程内后台任务、扩展世代所有权、`MAX_PENDING < MAX_RETAINED` 淘汰不变量、`asyncio.wait` 非侵入等待 | `runs.py`、`extension.py` |
| **第 3 篇** | [03-checkpoints-and-resume.md](03-checkpoints-and-resume.md) | `CheckpointStore` 6 道磁盘安全防线、预写 `interrupted` 与回滚、`subagent_resume` 信任防降级与双轨续跑 | `checkpoints.py`、`runs.py`、`extension.py` |
| **第 4 篇** | [04-workflows-fleet-and-testing.md](04-workflows-fleet-and-testing.md) | 声明式多阶段工作流、均分摘要预算与反提示注入、Fleet 侧栏与离线集成测试手法 | `extension.py`、`tests/test_subagents.py` |

> 想先看全局总览也可以参考上一级的 [LEARN.md](../LEARN.md)。
