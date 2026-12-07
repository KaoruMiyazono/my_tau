# 030 — Always-On V1 Step 3：事件消费、合批、静默与双 Host

## 计划和范围

从 Step 2 `0a4448f` 继续。先核对本目录约束、设计、Worker/Host/渠道恢复与真实公开 API，再完成：

1. 回合级 timer / brief / patrol 提示词和 SILENT 判定；
2. Worker 增加显式事件消费，保留旧 Telegram 与独立直查路径；
3. 3 秒可中断合批、执行准入记录、主/巡检会话隔离与清理；
4. 假 Host、FakeProvider、临时库验证后全量回归、完整 diff 检查、笔记和本地提交。

没有修改上游、根 tests、pyproject、真实配置或外部采集器。当前 Application/CLI 未启用事件模式，不启动服务、不注册 Step 4 工具、不启用主动 Telegram 推送。

## 结构：不是第二个 Agent runtime

`runtime/worker.py` 仍是同一个请求 owner，三种入口严格互斥：

- `factory`：既有 Telegram Agent 内存 FIFO；
- `query`：既有独立本地直查队列；
- `event_factory`：新持久化事件入口。

三者共享 `_execute`、`_process_job`、期限、取消、drain、固定诊断与关闭路径。原生 CodingSession 仍拥有全部模型、工具、历史和压缩；平台不复制消息树或新建扩展框架。只有一个 Agent 任务同时运行，主/巡检只是它选择的两个原生会话，不能同时运行旧 Agent owner 和事件 Agent owner。

本轮涉及：`runtime/turn_prompts.py`、Worker、Host 的两个小公开入口补充、store 合批预算、五个测试文件、README 与本笔记。没有新增表/第二连接/进程锁。

## 事件模式契约

```python
async def event_factory(mode, native_id):
    return await CodingSessionHost.open(
        settings, provider,
        session_id=native_id,
        fresh=native_id is None,
    )

worker = Worker(store, None, event_factory=event_factory)
worker.start()
# 授权、去重和容量检查后的平台 ingress 才能写入事件：
# store.insert_event(...)
# worker.wake()
```

示例仅说明组装契约，不能绕过 CLI 的真实许可/现有锁。新模式故意拒绝旧 `submit()`，避免同一 Agent 输入同时写 requests 和 events；Step 5 再切换 Telegram ingress、授权后容量检查、offset、跨表消息去重、生命周期与监督。当前 `capacity` 仍只约束旧内存队列，不是持久化 inbox 的配额。SDK 不得把共享 store 放进其他线程。

`start()` 先恢复事件，再创建唯一消费任务，立即扫 pending，不要求启动后再补一个 wake。每次查库前清 wake；查库期间到来的事件和信号不会被等待前的 clear 吞掉。空队列最多等 30 秒，也可显式 wake。时钟和等待函数均可注入；执行期限沿用既有 cooperative timeout。

## Claim、run 与停机

```text
pending → claimed → （仅普通文本 3 秒窗口）→ start_run → Host/原生操作
                    └ 停机：退回 pending       └ 完成：finish_run
```

- 必须先持久化 run，才允许打开 Host、切换/新建会话或调用模型/工具；ACK 也在 run 之后。
- 合批只取连续普通文本前缀，最多首条加 8 条；合计包含段间两个换行不能超过 16000 字符。超过预算的下一条保留 pending，不截断或拒绝整批有效输入。
- new/compact/resume、Skill、timer 不进入默认 3 秒等待。事件层只允许既有四种原生操作，prompt 中任意其它 slash 不会作为扩展命令透传。
- 合批中停止/取消 owner 时，将所有尚未准入 run 的 claim 一起退回；不打开 Host、不发 ACK/outbox。状态显示“消息合批中”。
- 尝试写入 run 后若存储失败，不在活进程中把它退回并继续执行；退出交给恢复判断。退回写入本身失败也不再自动尝试第二遍。
- 启动恢复沿用 Step 1：timer 无 running run 的 claim 可退回；已有运行记录的未知执行标 failed，绝不重跑。Telegram claimed 固定提示且不重跑。
- 正常关闭时先 drain 已开始操作，再把该 run 标 failed。Telegram 写固定中断说明；timer 停机中断不额外推送。保留 pending 的后来事件供下次显式启动消费。

平台完成与原生历史仍不是跨库原子事务；failed/取消/静默不证明没有读取、副作用或费用。

## 动态提示词和 SILENT

`turn_prompts.py` 是无状态装配，不改静态 System Prompt：

- 普通文本按领取顺序 `\n\n` 拼接，不塞平台模板；
- 普通 timer 增加定时说明、建立/发生/当前时刻、任务备注；
- Daily brief / 每日简报：只读依次查询状态与今日/昨日摘要，最多 6 行；
- Watch patrol / 腕表巡检：正常仅 SILENT，有数据依据的离线/采集停滞/异常才简短提醒；
- 重复任务追加“平台维护重复规则，不再 schedule_task 建下一次”。

日期依据执行时注入的 now 和任务 zone，不用旧 due 的日期冒充“今天”。未提供 zone 时明确按 UTC，不猜用户所在地；后续创建工具应保存明确时区。备注以 JSON 数据字段提供，不授予额外平台权限；模板的只读/医疗约束只是模型指导，不是 OS/工具权限强制隔离。

`is_silent()` 按设计规范化首尾空白、指定标点和大小写，只认空值或完整 SILENT，不通过包含某词猜测静默。timer：

- 无 ACK、无 progress，即使正常告警也不先刷阶段消息；
- 成功空回复/SILENT：run done、清空暂存 payload、零 outbox；
- 非静默正常回复：原文 final，不加“请求处理完成”的外层标题；
- 失败/取消/超时不按普通 SILENT 掩盖，使用安全诊断；显式停机中断单独静默收尾。

Telegram 普通回复中的 SILENT 仍作为文本展示，不误吞用户直接提问的回答。

原 Host 为交互体验把空结果改为中文提示，故 `RunResult` 新增内存标志 `empty_reply`：保留原 `.text` 行为，同时让事件 Worker 知道原生确实没有最终文本。没有把原始消息另存一份。

## 双 Host、fresh 与轮换

原 `open(session_id=None)` 会选择最近会话，直接拿来初始化巡检会读到主聊天。新增个人 Host 公开 `fresh=True`，仍调用既有 `_prepare(fresh=True)` / public native prepare/adopt；与显式 session_id 同传拒绝。事件工厂必须在该模式没有路由时显式 fresh，包括“巡检先建立、主聊天后建立”的情况。

Worker：

- 主 Host 只写 current_session，巡检只写 patrol_session；按 active_mode 执行/取消/drain；
- 传入已有编号时，工厂返回其它编号会在调用模型前失败，不替换路由；
- 两路不能使用同一编号；resume 不能自动选择当前保留的巡检指针；
- 巡检 context_usage.total_tokens 达到原生窗口的 80% 时，在下一次巡检操作前调用 public `execute('new')`，然后保存确认的新巡检指针，不改主指针；
- 不在已生成的告警后做可能失败的轮换，避免轮换异常吞掉已经完成的正常结果；旧巡检原生历史保留，不是安全擦除；
- 两个 Host 都在关闭任务里尝试关闭，一个失败不会跳过另一个；对外仍为固定安全诊断。

这不隔离宿主文件权限，也不隐藏 SessionManager 的原生会话索引。用户明确选择其它旧原生会话的行为不属于自动巡检混入主聊天的保证。原生 overflow/auto-compaction/retry 策略不复制、不改写，80% 只是轮换策略，不保证费用或 token 绝不会超限。

## 取消修正

旧 drain 会再次对已取消但仍在 finally 清理的 Task 调用 cancel，可能把清理本身打断。现在用公开 `Task.cancelling()` 检查，不向清理中的 operation 重复投递取消；先 shield 等待它结束，才取下一项或关 Host。多个 aclose 共享一个受 shield 保护的关闭任务，调用者被重复取消也等清理后再报告取消。

`/cancel` 仍仅取消当前 Agent 操作，不清 pending，不碰独立查询队列或采集器；若正在执行的是巡检，仅取消巡检 Host，不误取消加载着的主 Host。合批尚未开始执行时 `/cancel` 不取消那批输入，仍返回当前无活动 Agent 操作。

## 离线验收

新增 **64 项**，最终聚焦 **0.46s**：

- SILENT 正反例、三类动态模板、中英文前缀、执行日/时区、坏 slash/超长输入；
- 三消息一次原生操作/一个 ACK、3 秒假等待接收后续输入、命令/Skill/timer 不等待、不跨命令、总字符预算；
- batch 等待中与额外 claim 后停机退回，退回存储故障不自动二次写入；
- startup pending 扫描、查空期间 wake 无丢失；
- 准入/ACK/完成故障不调用或重做业务，重启不重跑已执行 timer；
- 两路懒加载/重开/轮换、错误工厂替换拒绝、resume/compact 保序；
- 巡检取消不碰主 Host、重复取消/关闭等待清理、两 Host 关闭故障脱敏；
- Query Worker 在事件模型阻塞时仍独立完成；TimerLoop → events → Worker → outbox 的本地链路；
- 真正 native CodingSession + FakeProvider 验证两份历史互不混入、三个回合 System Prompt 不变、真实空输出静默、fresh 不选最近会话。

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_turn_prompts.py \
  src/tau_personal/tests/test_event_worker.py src/tau_personal/tests/test_event_worker_failures.py \
  src/tau_personal/tests/test_event_worker_boundaries.py src/tau_personal/tests/test_event_native.py
  64 passed (0.46s)
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
  456 passed (9.96s)
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
  2703 passed, 2 skipped (146.87s)
uv run mypy
  125 source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
  33 source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

skip 仍是原 Windows/PowerShell updater。验证中的会话/状态文件均为临时合成数据；未读取真实会话、健康记录或凭证，未发真实网络或付费请求。测试只验证平台路由/协议与 FakeProvider 结果，不能证明真实模型遵从只读/SILENT、医疗正确性或生产/长期服务可靠性。

## 后续与使用限制

Step 4 继续原生 alwayson tools、运行上下文、工具白名单/显式开关；Step 5 再装配 TimerLoop/事件 Worker 与 `/waiting`，统一 owner 授权、容量/投递积压、跨表去重/offset、生命周期和监督。当前 Telegram 仍为旧 FIFO，不因本轮代码自动变为主动 Agent，也没有 3 秒合批或 `/waiting` 的线上行为变化。

未推送、启停服务或部署；无关未跟踪笔记保持原样。新增包仍不自动进入原 wheel，继续使用 `PYTHONPATH=src uv run python -m tau_personal` 源码入口。
