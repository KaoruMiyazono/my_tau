# S7 — 按职责整理目录，先保持行为不变

## 开始前计划

用户要求运行反馈/安全诊断，并将平铺目录拆开。本步只搬目录、调整 import/示例位置，先证明 native host、队列、持久化、CLI 行为不变，再做后续诊断与反馈。

## 新结构

- application/cli.py、config.py：启动、锁、显式配置。
- runtime/host.py、worker.py：CodingSession owner 和平台请求调度。
- channels/telegram/app.py、client.py、store.py：授权、Bot API、SQLite inbox/outbox。
- examples/config.toml：公开模板；私有 TOML 和运行目录不移动。
- tests/、dev-notes/：保留测试与每步记录。
- 根只留包级导出与薄 __main__ 入口，不堆旧模块兼容壳。

包级 CodingSessionHost/HostSettings/RunResult 与 `python -m tau_personal` 稳定。原平铺内部模块路径不保证兼容；旧笔记是历史记录，以本表/README 新目录为准。未修改 Tau 其他目录或 pyproject。

## 验证

- 七个搬迁模块去除 import 后 executable AST 与 HEAD 完全相同，SQLite/session schema/配置字段未变。
- 内部 **62 passed**（新增 2 个目录/稳定入口测试，`-W error`）。
- personal strict mypy **13 source files**、Ruff/format、diff 空白通过。
- 完整 native 联合回归放在最后运行；不把这一切片声称为完成所有后续功能。

## 运行边界

不读取真实配置/日志，不连接服务，不自动重启或停止当前 Bot。已运行进程不会自动加载这些源码改动；全部切片完成后用户需自行重启。原生 Agent 的会话数据不迁移。
