# 032 — Always-On V1 Step 5：Telegram 装配与离线验收

## 计划与基线

Step 4 已独立提交 `1c8293c`，本切片仅完成 Step 5：启用时装配 TimerLoop/事件 Worker/原生工具 binding，加入本地 waiting、统一消息去重/容量、监督与停机，保留默认旧路径，再离线端到端和全量回归、完整 diff 检查、笔记与单独本地提交。

没有启停、部署、推送或改真实配置。实现、测试、示例、人格说明和笔记都在 `src/tau_personal/`；未动上游、根 tests、打包或外部采集器。旧的无关未跟踪笔记未读取/暂存。

## 应用装配与权限

- `runtime.alwayson_enabled` 默认 false：既有 Agent FIFO 保留，无 TimerLoop、无定时工具、无默认定时任务。
- true：Application 创建一个事件 Worker、一个借用同一 store 的 TimerLoop、AlwaysOnBinding，再启动消费者和生产者；工厂按明确 native_id 或 fresh=True 创建主/巡检 Host。
- 开启表示允许运行已建立任务时自动请求模型（SILENT 也可能计费），必要时发送 Telegram；它不是采集授权，也不是医学质量或零披露保证。
- 身份、owner/private/nonbot/start-time、Bot suffix、HTTP 白名单、绑定和原进程锁不变；授权先于消息事件入库和本地 waiting 操作。
- CLI/SDK 仍沿用显式模型配置、宿主工具许可和独立采集许可；本轮没有新建 launchd/自动重启机制。
- SDK 可注入 Application clock、wait_fn、batch_wait 和 mode-aware event_factory。旧 factory 不能与主动模式混用，以免隔离路由失真；默认工厂完整提供 Step 4 binding。

关闭功能不会删除旧任务/原生记录。关闭时 `/waiting` 仍能查看/取消；已经产生的 outbox 继续原有投递规则，不承诺关闭开关等于撤回消息。重开时已知未执行 pending 可恢复；有运行记录的未知执行不重跑。

若此前只有巡检、没有主指针，关闭功能后旧模式不能把“最近巡检会话”自动当作主聊天；此场景显式 fresh。原来的纯旧模式无路由时选最近原生会话的兼容行为保留，并由原测试验证。

## 全局去重与事务

`ChannelStore.admit_event()` 一笔事务：

1. 复用全局 requests 的 message_id/digest 去重，含既有直查/命令记录；
2. 验证操作/文本、pending 容量和投递积压；
3. 接受则写 events，并把 requests 标记 `event`；拒绝则写固定拒绝投递记录；任何 SQL 故障整体回滚。

`requests.status='event'` 只是 digest-only 去重 ledger，不存正文、不启动第二份执行状态机；业务执行状态只由 events/runs 拥有。旧 recover 不把 ledger 当 accepted/running 自动恢复。反向的旧命令 claim 也检查历史/SDK 直接写入的 Telegram events，防止同一 mid 换入口执行取消或模型。已有 ledger 能辨认重复/冲突；旧 SDK 事件终态清掉正文后只保守认作已处理，不声称可重建原内容。

offset 在持久化准入/拒绝后前移；它与原生历史不是跨库原子事务，offset 也没有和准入合并成一笔事务。崩溃后重送同一更新由 durable 去重阻止再次执行，不靠重建模型结果弥补投递。

## 容量与公平性

- 事件入口 pending 上限 8；同循环读取后才准入，拒绝不留下可执行事件。
- pending/sending outbox 达 32，新的 Agent 事件拒绝、定时入队暂缓；本地 waiting 控制操作仍可进独立队列，以便取消积压。
- TimerLoop 每次入队前检查相同阈值，受限不推进 timer，也不对过期 due 零等待忙循环；等待正常检查周期（默认 30s）或 wake 后重新按最新时刻/迟到规则计算。
- 已准入任务仍可能产生结果/进度，已有 SDK inbox/历史/失败 outbox 也可能很大；这些阈值不是整库容量或严格最大 outbox 数保证。已准入的后来事件不因关闭而删除。
- 模型和巡检共用一个 Agent owner；本地 watch/health/waiting 仍一 active + 8 pending，与 Agent 解耦，但不是任意并发/实时优先级保证。

## 本地 waiting

`/waiting` 或 `/waiting cancel t3` / `m12`（支持自己的 Bot suffix）。坏参数返回用法、外 Bot suffix 忽略，不会回落为自然语言模型请求。关闭主动模式也可使用。

Application 直接调用 waiting 模块，SQLite 不送到线程；health 文件查询保留原来的读取线程及 drain。waiting 取消会改平台状态，ACK/通知明确“本地待办操作”，不伪装成纯只读。

不打开 Host，不新增原生历史/统计；结果仍经 Telegram 并保存在平台 outbox。消息只列元数据；不把 direct `/health` 结果从 outbox 正文偷渡进模型。t 取消未来重复，m 取消尚未尝试的整组；发送/未知/已处理时条件更新拒绝，不作撤回承诺。队列中等待的取消不保证抢在 sender 前执行。

## 生命周期和租约

TimerLoop Task 与 poller/sender/两类 Worker 一起监督；定时引擎异常会停止整个应用，不在后台静默失效或自动重启。

关闭顺序：

1. 撤销 binding、设置 timer stop、取消 poller；join 生产者；
2. 关闭两类 Worker：合批退回、当前操作取消并等 native/读取清理、两个 Host 均尝试关闭；
3. 取消并 join sender；最后关闭唯一数据库连接。

sending 中断保留未知状态，经原 recover 变 uncertain，不自动重送；已完成 run 不重新执行来补消息。取消和程序退出均不证明远端没有工具效果或费用。

集成强化 RunLease：除结束时失效外，还保存公开 asyncio Task，并拒绝父 Task 已收到取消的上下文。即使父任务仍在 finally 清理，复制旧 ContextVar 的子任务也不能继续写。绑定/租约不是宿主沙箱；受信扩展仍可绕过自己的 Python 接口，不作 OS 安全隔离承诺。

健康人格补充可用时的三个平台工具、费用/隐私提示和确认编号，仍保持只读采集工具/医疗边界。它是一次功能版本说明更新，不把逐轮 timer 元数据写进静态 System Prompt；逐任务确认仍是模型指导，不是硬审批。

## 离线验收

新增 **23 项**，最终聚焦 **0.48s**。Step 1–5 全部 Always-On 专项合计 **221 项**，合并运行 **1.17s**（13 个显式测试文件）；这是本次离线测量，不是持续性能保证。

本切片覆盖：

- 授权前拒绝、各类 waiting 参数/suffix、不调用模型、不进事件；
- 新旧入口同 mid 去重/冲突、offset 前移、ingress SQL 故障全事务回滚、历史 SDK 事件占用；
- 真正 FakeProvider + native 工具建立任务 → 假时钟到期 → TimerLoop 唤醒 → 独立 Host → SILENT 零新增 outbox，重启不重发；
- 模型阻塞时 waiting 仍完成；关闭模式也可取消保留任务；
- pending 容量、投递积压暂缓、非忙循环及排空后继续；
- 启动第二 owner 失败完整清理、TimerLoop 故障监督、生产者先停/合批退回/DB 最后关闭；
- 只有巡检后关闭模式不误选历史、运行未知不重跑、投递未知不重新生成/发送；
- 父取消仍在清理时，复制上下文子任务被拒绝。

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_alwayson_app.py \
  src/tau_personal/tests/test_alwayson_lifecycle.py
  23 passed (0.48s)
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
  501 passed (9.58s)
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
  2748 passed, 2 skipped (146.38s)
uv run mypy
  125 source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
  36 source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

两项 skip 仍是原 Windows/PowerShell updater。只用临时合成配置/库/会话和 Mock Telegram/FakeProvider；没有真实模型/网络、健康数据、凭证或历史读取。测试不证明真实模型遵从、医疗质量、隐私合规、生产准点或长时间 Telegram 稳定性。

## 交付状态

设计 Step 1–5 均完成离线实现；Step 4 和本 Step 5 分别本地提交。没有修改真实私有配置、建立真实任务、启动/关闭服务、部署或推送。启用、真实收费验证、长期运行验收仍须另行授权；默认 false 安全保留。所有新增代码只通过源码入口运行，未修改原 wheel 配置。
