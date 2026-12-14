# 028 — Always-On V1 Step 1：平台状态与事务基础

## 目标与开发前基线

用户要求按 [Always-On V1 设计稿](always-on-v1-design.md) 开发，并先做 Git 提交。

- 先提交设计文档：`2257b3d docs(personal): checkpoint always-on v1 design before implementation`。
- 本切片仅完成设计 Step 1：三张状态表、全部核心 CRUD/事务方法、旧库兼容和离线验证。
- 实施前明确三个边界：执行未知不重跑、消息合批不能跨命令、收件箱正文只能暂存而不能成为第二份 Agent 历史。
- 实现、测试、README 和本笔记均在 `src/tau_personal/`；没有修改上游、根 tests、打包配置或外部采集器。无关未跟踪笔记未读取/暂存。

## 为什么需要这些表

CodingSession 继续拥有唯一的对话历史；平台只记录“什么待处理、什么已开始、什么待投递”：

- `events`：Telegram/Timer 事件的暂存、稳定外部编号及处理状态；`UNIQUE(source, external_id)` 防止相同事件再次入队。
- `timers`：用户建立的未来任务及下次触发时间。任务备注是调度元数据，不是聊天历史。
- `runs`：一次执行关联的事件编号、开始/结束和运行状态；不存模型消息或工具结果。保留 `pending_call` / `pending_hash`，V1 不实现审批。

`channels/telegram/alwayson_store.py` 只是方法 mixin 和行类型，不自行创建连接、线程、进程、任务或 Agent。`ChannelStore` 仍是唯一连接 owner，沿用 `synchronous=FULL` 和原有投递分段方法；共用 `_atomic()` 实现 `BEGIN IMMEDIATE` / commit / rollback。

构造时在绑定校验后，以一笔 DDL 事务 `CREATE TABLE/INDEX IF NOT EXISTS`。四张旧表、绑定版本、短会话号、当前会话指针、原有请求和 outbox 记录不改写；DDL 失败会回滚并关闭连接。`runs.status` 不加封闭的 SQL CHECK，以免未来扩展状态必须重建表；本轮 Python 写接口只允许 V1 状态。

## 事务契约与安全修正

### 1. Claim 不是执行，run 才是执行准入记录

消费者必须先 `start_run()` 持久化，再打开 Host 或执行原生操作：

```text
pending → claimed → start_run → 原生操作 → finish_run → done/failed
           └ 未进入 run 时可因合批停机退回 pending
```

`start_run` 验证已领取、source/mode 一致、有序且不重复的事件编号，以及这些事件尚未被另一 running run 占有；多事件 run 只能包含普通可合批 prompt。已有 active run 的事件不能经 `mark_events` 退回。

设计原文把所有 timer 的 claimed 都退回 pending，会让崩溃前已执行的模型/工具重跑，违反已有安全红线。本实现收紧为：

- timer claimed **没有 running run**：可退回 pending；若父定时器已经取消，则改 cancelled。
- timer claimed **已有 running run**：标 failed，不自动重跑，也不自动生成额外 Telegram 提示。
- Telegram claimed：标 failed，并排队固定中文恢复提示；不复制原始正文。
- 中断 running run 一并标 failed，过期 pending progress 标 obsolete；恢复重复调用不会重复提示。

`recover_events(now_iso=...)` 可注入恢复时间；系统时钟回退时，结束时间不早于开始时间。现有 `recover()` 继续处理旧 requests 和 sending → uncertain；未来接入时必须分别处理两类状态，不能对同一输入同时创建两套 Agent 执行记录。

这不是工具 exactly-once。SQLite 与原生历史、远端调用之间没有跨系统事务；取消或 failed 也不证明没有读取、工具副作用或费用。

### 2. 完成与投递同一笔事务

`finish_run()` 原子完成：run 终态、关联事件终态、正文逻辑清空、pending progress 作废、可选 final/failed outbox 插入。中途构造投递或 SQL 失败会完整回滚；重复完成拒绝，不再次发布。

仅 timer 可传 `silent=True`；此时不产生 outbox。**本阶段不解析 `SILENT` 字符串，也不接入 Worker/ACK 策略**，文本协议留 Step 3。done 且投递未知的 run 不会重新执行或再发布；原 sending 不自动重送。

### 3. 合批保序与暂存正文

`claim_batchable_prompts()` 只领取 pending 队首的连续普通文本前缀，默认最多 8 条；遇到命令、timer、不同 mode 或显式不可合批标记立即停止。`/skill:...` 即使内部 kind 为 prompt，也不是普通文本。不能先过滤所有 prompt 再合并，否则会越过 `/new` 改变会话语义。

pending/claimed 时保留执行所需 JSON，整体上限 64 KiB；进入 done/failed/cancelled 时改为 `{}`。行 repr 隐藏 payload / timer note / idempotency_key。**逻辑清空不是安全擦除**：SQLite 页、备份及已有 outbox/原生历史仍可能保留内容；不提供加密、磁盘配额或零留存保证。

### 4. 定时与取消

- UTC 字符串必须是真实日期且精确为 `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`；拒绝 Z、无微秒、naive、非 UTC，避免 TEXT 排序混乱。
- daily/weekdays 验证 HH:MM 与显式 IANA/固定偏移；interval 严格为 5–1440 整数分钟，默认 isolated；不把 bool 当整数。
- 本阶段不计算下一次、DST、工作日、1 年上限或迟到窗口；这些留 Step 2/4。
- due 查询默认每批最多 128 条，可显式调整到 1000；同到期时间按 id 排序。后续 TimerLoop 必须持续处理剩余到期项。
- `advance_timer()` 只前移 pending 的重复任务，不能倒退、复活取消项或推进单次任务；`mark_timer_fired()` 只处理 pending 单次任务。
- `t` 取消使用状态条件更新，并清掉该 timer 尚 pending 的内部事件正文；不强制中断 claimed/运行中的本轮。未执行 claim 若在重启恢复时发现父 timer 已取消，不再复活。
- `m` 取消整组分段，仅整组都在 pending/failed 时成功；任一段 sending/sent/uncertain/obsolete 均拒绝，避免声称撤回外部或未知投递。取消消息不等于取消生成它的操作。
- `r` 留位，V1 返回不支持。`patrol_session` 独立写 meta，不改 `current_session` 或主会话短号。

## 离线验证

新增两个测试文件，共 **53 项**，聚焦运行耗时 **0.20s**：

- 旧四表升级、原行/会话指针/投递重试时间不变、DDL 故障回滚；
- UTC 校验、幂等插入、FIFO、命令/mode/timer/Skill 合批屏障；
- run 所有权、非法退回、完成失败注入与事务回滚、终态正文清空；
- 静默 flag 无 outbox、完成后未知投递不重执行/重发；
- 重启只退回未执行的 timer、取消后不复活、恢复提示幂等；
- 定时规则/区间校验、短号范围、两连接验证乐观锁、整组分段取消。

最终检查：

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
  333 passed
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
  2580 passed, 2 skipped (146.39s)
uv run mypy
  125 source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
  29 source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

中间一次全量运行出现失败标记，并在 300s 工具超时前未输出最终诊断；原因未定位，不把它当作通过，也不凭此归因上游。之后用 `-x` 全量重跑得到上述 2580/2，未修改上游测试规避问题。测试不证明重复运行稳定性或真实模型/长期服务可靠性。两个 skip 仍为原 Windows/PowerShell updater 测试。

## 尚未交付与后续

没有 TimerLoop、真实 3 秒合批等待、动态提示词、SILENT 文本判断、双 Host 路由、Extension 工具、`/waiting` 或 always-on 配置开关。既有 Application/Worker 仍走旧路径；本轮只在其将来打开 ChannelStore 时增加空表，不自动创建任何任务或调用模型。

下一切片按 Step 2 实现假时钟/可注入等待的 `runtime/timers.py` 和 `runtime/waiting.py`，再逐步接入 Step 3–5。所有代码只通过源码入口运行，仍不自动包含在原 wheel。

未读取真实凭证、历史或健康记录，未请求真实网络/模型，未启停服务、部署或推送。所有数据库均为临时合成数据；真实服务状态仅沿用上次确认，不作持续监测保证。
