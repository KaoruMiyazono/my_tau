# 043 — P3：async Source / Sender / 统一 Service（离线）

## 结论与授权范围

基线 `b6dcb7d`。用户明确要求“做 P3”；按已批准 [039](039-approvals-and-multichannel-proposal-pending-review.md) 的 D1–D12 和逐片最小实现→离线测试→完整 diff→devnote→独立本地提交流程执行。

**P3 已完成默认 Telegram 的 Source/Sender 拆分、中立 async Service/Dispatcher，以及显式 SDK 的多路由 Worker/Timers 装配边界。** 旧 Application 公共 start/handle/send_one/aclose/run 委托相同权威对象；原鉴权、全部命令、FIFO/3 秒合批、独立查询队列、只读健康工具、记忆权限与 Collector 外层监督保持兼容。没有第二个 Agent、平台 DB 连接或自建对话协议。

本轮只改 `src/tau_personal/`，不改 Tau core、根 tests/pyproject/上游文档/采集器。没有读取真实配置、凭证、平台库、Native 历史或健康数据；没有真实模型/Telegram 请求、Web listener、服务启停、部署或推送。根无关未跟踪 `dev-notes/bot-telegram-data-path.md` 不读、不改、不暂存。全部状态与 Native 文件来自测试临时合成目录，HTTP 仅 MockTransport，模型仅 FakeProvider。

## 为什么拆分、现在由谁拥有

以前 Application 同时做鉴权/命令解析、poll、队列装配、发送、监督和关闭。现在：

```text
TelegramSource.prepare（getMe / webhook）
  → Service bootstrap（同一个 PlatformStore / MemoryRuntime）
  → 一个 Agent Worker + 独立本地 query Worker + Timers + Dispatcher
  → 最后开放 admission，run 时启动受监督的各 Source

Source.run → BoundIngress.accept → events / 默认 Telegram 本地命令
                                   ↓
                            CodingSession（唯一 Native 环境 owner）
                                   ↓
                            原 route 的 outbox
                                   ↓
                     Dispatcher → 注册的本通道 Sender
```

- `alwayson/models.py / ports.py`：实际消费的 Principal、PreparedSource、VerifiedInbound、IngressReceipt、SendOutcome 与 AsyncSource/Ingress/Sender Protocol。VerifiedInbound 没有可由请求体指定的 owner/route/source='approval'/reply_to 字段。
- `channels/telegram/source.py`：原 owner/private/nonbot/date/message_id 校验、suffix/命令规范化、long poll/退避/cursor；不直接调用 Worker、工具、Agent 或 Sender。未知/错误参数仍本地拒绝。
- `channels/telegram/sender.py`：原 TelegramClient 与 UTF-16 chunks；固定发送结果 DTO，不持有 DB/模型。默认 Sender 只接受默认 route，不能借另一 peer 的路由误发到原 chat。
- `application/service.py`：唯一生命周期/监督 owner；显式 bootstrap 注入资源，核验默认 prepare binding 与平台原绑定完全一致、registry/Agent/query owner/routed Always-On 配套后才开放入口。启动失败逆序清理，固定安全错误，无半套运行或自动重启。
- `application/dispatcher.py`：唯一 outbox claim owner；async lock 串行化手动 send_one 与后台 loop，各实例轮转领取，无缺 Sender→Telegram fallback。
- `channels/telegram/app.py`：保留构造、公开方法、store/worker/timer/memory/task 等兼容访问，负责默认 Telegram 本地命令与配置资源桥；不复制 poll/sender/监督/关闭实现。

**锁和借用资源的 owner 没变**：原 CLI 仍在外层持 `telegram.lock`、关闭 Provider/HTTP transport、独立监督经授权的 Collector；Service 在持锁环境内拥有平台/记忆与内部任务。直接 SDK 调用方也必须先持权威进程锁并提供可信 bootstrap/adapter，不能因 async Service 存在就省略单 owner。Adapter 的 aclose 不擅自关闭共享借用 transport。

## 中立入口不是网络鉴权服务器

BoundIngress 把 prepare 返回的可信 principal/capabilities、instance 与注册 conversation/route 固定在实例能力上，入站不能覆盖它们。默认 Source 保留真实 Telegram 认证逻辑；SDK Mock 的 principal 来自受信测试映射，不来自 JSON 自报 owner。所有消息仍须通过数据库 route/scope version 校验和已有短事务去重/回压。

默认 Telegram 的本地命令经原 requests/receipts 统一 message_id ledger，普通主动请求经 events；控制/查询不混入模型合批。offset 仍单独使用 update_id+1，先准入/处理成功或明确忽略，再推进 cursor。

**非默认 SDK Ingress 目前只准入普通 prompt**，有界 external_id/正文/队列/发送积压，返回 accepted/duplicate/conflict/rejected/closed；不把 Web external_id 强转整数塞进 legacy requests。其它本地控制/审批 operation 明确拒绝，不能作为模型消息绕过能力检查。本片没有通用跨通道本地 ControlJob/命令 API；后续审批答案仍须按 P6 的原路由/ACL/独立控制容量实现，不能复用这个 prompt 入口。

默认不注册新 Source。多通道仅由显式 `Service(..., multichannel=True)` + P2 `ServiceScope` 的可信 SDK bootstrap 注入；必须是 routed event Worker、同 store 的有效 AlwaysOnBinding 和 routed TimerLoop，不支持 legacy FIFO 偷开第二通道。没有新增 TOML 多通道/审批开关、HTTP/WS 实现或端口监听；真实 Web 的鉴权/CSRF/限流/会话安全尚未实现。

## Worker、Native 与定时来源闭环

- 新 `routed_factory(route,mode,native_id)` 只给可信 Host 工厂；空 native route 必须 public open(fresh=True)，有值严格恢复该 ID，不选其它通道最近历史。SDK 工厂须使用 alwayson_enabled profile，Worker 在执行前核验，避免错误 profile 给生成输入自动记忆权限。
- 一个 Agent Worker 全局串行执行，主/巡检按 `(conversation,mode)` 保留。最多 **4 个 conversation、每个 main/patrol**；只在前一操作 settle 后 LRU 淘汰，关闭 Host 不删除 native route/history；再次命中走 public prepare/adopt 恢复，不重放模型/工具。
- 普通合批保持默认 3 秒、首条+最多 8 条/16000 字符；仅同实例/route/conversation/mode/source 的连续普通文本。不同 conversation、timer、命令均为屏障，web prompt 使用同一 plain-input 验证，不允许伪造平台 timer/approval。
- run 首先 durable admission，真实 Host 准备/切换后调用 P2 bind_run_session 一次记录实际 Native ID。prompt/compact 在调用前绑定；new/resume 在确认实际切换后绑定，不拿移动指针猜旧 run。旧 run 的未知 ID 仍不回填。
- RunLease 增加来自 durable run 的 route 快照；schedule_task/list_waiting/cancel_waiting 用它限定数据归属。新增 timer 保存原 conversation/reply route，routed TimerLoop 按其原路由插入事件；默认旧 TimerLoop 仍拒绝外路由。
- waiting 仍只查询发送元数据，不读取 outbox.text；按 route 过滤/取消，不能看见/取消另一通道任务或消息。真实工具调度测试覆盖 web main→schedule_task→web patrol→原 Sender，主会话不被巡检替换。
- 进度/ACK/最终回复经同一原 route；timer SILENT 逻辑不变。恢复 started/claimed unknown 不自动重跑，通知回原路由；未开始的已知 pending 留库，不变成停机时额外模型调用。

CodingSession 仍唯一拥有 prompt/tool/compaction/history，未访问其私有字段、构造原生 JSONL 或模拟旧工具结果。新增 Source/合批/timer 不获得 M3 人类原文 provenance；主动模式的自动召回/M4 蒸馏仍跳过，显式 memory 工具和原独立辅助费用许可不变。Service 持一份可借用 MemoryRuntime，未合并/迁移 memory.db 的 WAL/schema。

## 投递与关闭的安全语义

Sender 只投递已领取的本通道分段，返回 sent/refused/retry_after/uncertain/fatal。Telegram 仅明确 429 且 retry_after 在 1–60 秒才进入最多 3 次原策略；其它未知结果不自动重发，不重新生成模型回复。格式错误的 retry/未知异常保守标为 uncertain；fatal 先落状态再监督停机；默认 façade.run/send_one 保留原安全 TelegramError 类型与 HTTP/API 分类，不因中立 DTO 丢掉诊断。缺 Sender 留 pending 且不妨碍已注册 Sender 处理其它通道，不把待发内容改投默认 chat。

**本片加强在途取消结算**：Dispatcher 的 send 被取消时，在 DB 关闭前将 sending 持久改 uncertain 并阻断剩余分段；不是等下一次启动才发现 unknown。此结果不证明远端未发送。

反向关闭：

1. 关闭全部 admission、撤销旧 Ingress，stop/join Source 及其解析；晚到 callback 返回 closed/不碰已关闭 DB。
2. 撤销 AlwaysOn 工具能力，stop/join Timer producer。
3. 取消并 drain Agent/query Worker 和所有已打开/缓存 Host；仅等待已开始操作清理，不执行全部 pending。query 线程和记忆写入可能已发生，原 shield/drain 契约保留。
4. 停 Dispatcher 新 claim，cancel/join 在途发送并结算 uncertain，关闭 adapter 自有资源。
5. drain/关 MemoryRuntime，最后关平台 DB，再由外层释放锁与 borrowed Provider/transport。

默认 grace 仍为 0，不新增正数 grace 配置，不承诺取消回滚、未读数据、零延迟或无费用。关闭自身使用 tracked task + shield，多次外部取消也不提前关闭 DB。一个 adapter.stop/close 失败仍继续清理其它 owner，最后只报告固定安全关闭错误。Collector 未纳入 Worker/Source 工具控制，`/cancel` 不会停采集。

## 66 项新增离线证据与全量结果

新增 `service_p3_fixture.py` 与四个测试文件：

- 同源重复/冲突、跨通道相同 external_id、实际 FakeProvider 输入历史隔离、Native ID 一次绑定、缓存淘汰/重启恢复；不以脚本回答文本声称模型语义正确。
- Mock async Source→Ingress→唯一 Worker→原 Sender；cursor、能力/过期 route、关闭后的晚到 callback；非默认控制/approval 注入拒绝。
- 跨 route 合批屏障、同 route 合并、真实 Native schedule_task 工具/原路由巡检、元数据 waiting 隔离。
- 发送结果/429 边界/三次上限/未知不重发、并发手动调用只领取一次、缺 Sender 不全局阻塞、发送中取消立即结算、fatal/异常安全监督。
- prepare/bootstrap/registry/default binding/Worker/AlwaysOn 配套/第二 Agent 等启动失败，全部不开 admission；Source 异常停机、批次停机保留 pending、started foreign unknown 不重跑/不串通知。
- 实际阻塞 FakeProvider 的原生清理期间，确认 Sources/Timers 先停、DB 仍开；多次取消 close 后继续 drain，活动事件 failed、pending 不执行、无第二次 Provider 调用。
- Telegram 的 owner/private/type/date/后缀/命令、getMe/webhook 顺序、Sender 固定错误映射/目标拒绝/借用 transport；Service/Worker AST 不 import Telegram/httpx。

原有 815 项全部保留执行，含所有旧命令、默认关闭、3 秒合批/容量、Native 双路由、健康只读、查询线程 drain、M1–M5、P0–P2/真实一次性 SQLite 崩溃与竞争。没有为适配本片修改旧测试或降低断言。

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_service_routing_p3.py \
  src/tau_personal/tests/test_service_delivery_p3.py \
  src/tau_personal/tests/test_service_lifecycle_p3.py \
  src/tau_personal/tests/test_telegram_ports_p3.py
# 66 passed in 0.76s
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 881 passed in 22.47s
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3128 passed, 2 skipped in 184.99s
PYTHONPATH=src uv run mypy
# 125 native source files
PYTHONPATH=src uv run mypy --strict --exclude '/tests/' src/tau_personal
# 66 personal source files
# 新增 5 份 helper/test 亦 strict mypy 通过
PYTHONPATH=src uv run ruff check src/tau_personal
PYTHONPATH=src uv run ruff format --check src/tau_personal
# 140 files
```

最终 UTC 日志 `/tmp/my-tau-alwayson-p3-final-utc.log`；两项 skip 仍是原 Windows/PowerShell updater。完整审阅启动/关闭、默认 façade、Source 命令/鉴权、Dispatcher 结果分类、路由/Native/lease/timer/waiting、测试与文档的 staged/unstaged diff，并运行 diff --check。最后审阅发现后台 fatal Telegram 投递的异常类型兼容缺口，已修复 façade.run 的安全错误转换、补第 66 项端到端 MockTransport 回归，再重新跑全部检查与 UTC 全量。完整差异存 `/tmp/my-tau-alwayson-p3-reviewed.diff`。

## 下一步与不作的承诺

下一片 P4 为审批 V3 存储/规则/hash/code/CAS/期限/待办基础；P5–P6 才能 hard Park/批准后单次 effect/持久结果，P7 才是含审批/ACL/共享记忆的完整 Mock 多通道验收。现在不是产品审批就绪或真实 Web 可用。D7 **默认不自动请求模型解释**不变。

这批离线测试不证明真实模型语义、医学/隐私合规、完整 DLP/OS 隔离、分布式 exactly-once 或生产可靠性；SDK/Extension 仍有宿主权限。个人包仍为源码使用，不自动进入原 wheel/scripts。真实配置、迁移/模型外发、启停/付费调用/部署/推送均需另行授权。
