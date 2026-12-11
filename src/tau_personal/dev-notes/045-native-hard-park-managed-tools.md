# 045 — P5：受限托管工具、Native 硬 Park 与 Worker 释放（离线 SDK）

## 结论与边界

基线 `3c2d844`。用户在 P4 提交后要求“继续跑”，随后再次确认继续；按已批准 P0→P7 顺序实施 P5，继续逐片离线测试、完整 diff、devnote、独立本地提交，不推送。

**P5 已完成**：受限托管 profile、可信描述符/原始 executor 登记、最终执行边界冻结 post-hook 参数/真实 call ID、原子平台 Park/输入终结/审批卡、公开 Native cancel+drain、原始持久条目核验后 ready、结构化 ParkedOutcome 与 DB 权威收尾、会话屏障/另一 conversation 继续、无模型恢复/不能确认则 stale。

**只通过显式本地 SDK binding 验证**，没有放开产品开关。P4 的 `runtime.approvals_enabled=true` 仍固定报“尚未就绪”，默认 Application/Service 不创建本桥。没有内置可审批业务工具、真实 Web/端口、主人答案/ACL/控制队列、直接批准 effect、期限 producer、结果 event/CustomEntry 回灌或审批槽释放；这些是 P6/P7。D7 默认不自动调用模型解释不变。

所有改动位于 `src/tau_personal/`，未改 Tau core、根 tests/pyproject/上游文档/采集器。不读改真实配置、凭证、平台 DB、Native 历史或健康数据，不调用真实模型/Telegram、不操作真实服务、不部署或推送。Native 文件全是测试临时合成数据；进程中断测试只创建/清理自己的一次性子进程。无关 `dev-notes/bot-telegram-data-path.md` 不读、不改、不暂存。

## 1. 不是给任意工具名套一个 ask

`runtime/tool_registry.py` 提供 frozen ManagedTool/ManagedRegistry：

- 只接受受限 `managed_...` 名称，不能把 bash/write/edit/MCP 等现有工具隐式变为可恢复业务。
- 保存精确 raw ToolExecutor 强引用、canonical schema/hash、implementation revision、固定标签、纯参数验证、descriptor 允许的效果预览、结果过滤器、有限 timeout、read_only 和明确效果/unknown 不重试契约。
- 参数验证/预览各用独立 JSON 深复制，禁止校验器或预览器偷偷修改默认值/参数；动态默认值必须在进入这个最终边界前落实。
- 新 managed 能力必须有显式 allow/ask/deny 规则 revision，不能借 P4 缺省 allow 暴露新高危能力；启动和最终调用均检查。allow 的正常工具调用仍可能有副作用/成本，deny 只拒绝本工具，不假称取消整个模型回合。
- allow 的结果先经登记过滤器与 8000 字符界限，不通用转发原始异常或工具进度。本片无批准后的 bypass/effect API。

描述符是可信本地审计契约，不是自动证明 Python 函数无危险/幂等；revision/schema hash 也不是 OS 沙箱。SDK/受信 Python 代码依旧有宿主权限，恶意插件直接调 raw 函数属于该信任边界之外，不能宣称完整隔离/DLP。

Host 显式借用 `ApprovalRuntime` 时，拒绝 auto_compact、外部/项目 extensions、Skills、项目 trust 等未支持组合。只装配个人目录受信领域扩展与 `extensions/approvals_tools.py`；Native allowed_tool_names 排除通用 coding 工具，包含登记 managed tools 和已明确启用的现有健康/记忆/调度工具。health profile 不能借此增加非 read_only 托管工具。

因此不靠“同名/schema 相同”猜 executor 身份：未知扩展不能先注册抢名字；登记在自己的 ExtensionAPI 上，adopt 与每次调用前检查资源诊断/许可/managed schema，重复登记诊断拒绝调用，实际 executor 来自登记时捕获的对象。不能证明的组合拒绝，不读 Native 私有注册表。

## 2. 短期能力与真正的最终边界

`runtime/approvals_runtime.py` 通过显式 ContextVar 在 native prepare 时绑定自己的托管扩展，保留公开、generation-bound 的 ExtensionAPI，过期代际在后续 prepare 时清理。没有往 os.environ 塞服务句柄。

每次 Host.execute 建立短期 Turn，绑定真实 session、platform store、当前 RunLease 与 owner task；Native 的公开 tool_execution_start 事件记录实际执行 task、call ID/name，最终 wrapper 一次消费该 token。校验 Native session 正在运行、API generation/session ID、task、父任务取消状态和 run=running。复制 Context 后另起 task、saved executor/旧会话闭包、已 park 的 RunLease 均不能获得执行权。

冻结发生在最终 executor，而不是缺 call ID、可能仍会改参的 tool_call hook。测试在 genuine ExtensionAPI 上追加受信合成 hooks，先改最终 nested args、再改返回文本；仍冻结 FINAL 参数/真实 ID，且不能靠改 pending 文本恢复模型循环。该测试 hook 不是产品外部扩展开关。

## 3. 一笔事务完成平台 Park

`alwayson/parking.py` 在原 PlatformStore 的同一连接/BEGIN IMMEDIATE 内：

1. 检查独立的审批通知容量（全 scope 最多 384 个 pending/sending approval groups，即 128 槽×request/remind/terminal 三类；本片只生成 request）。不被普通 outbox 32 项积压挡住必要卡片，但不是无限容量。
2. 复用 P4 reserve/version CAS，冻结 envelope/hash、随机码、唯一 request/slot，run=parked。
3. 核对原事件 ownership/claimed 状态，将本 run 原输入 events 终结并清 payload；不是伪装 timer SILENT 或普通失败。
4. 使用保存 route 和可信安全摘要写唯一 `approval:<run>:request` 卡片；最多 10 个 codec parts，缺 codec/超容量失败整笔回滚。
5. 仅作废该实例/route/run 的未发 progress，最后提交。四个事务 fault seam 与 committed seam 只用于合成故障测试。

卡片不 dump 参数、不显示原生思考/异常/工具结果；当前 SDK 卡片明确提示审批操作尚未开放，不把它当作已执行证明。未来 P6 再放入真正 approve/deny 用法与控制队列。

COMMIT 后旧 run 不再 running，旧 RunLease 立刻失效；Turn 同时撤销，再调用公开 `CodingSession.cancel()`。返回固定 pending tool result，继续消费/关闭 Native generator，**不在 executor 栈等主人回答**。不用 terminate=True 假装硬取消，不改 Native loop，不伪造或覆盖旧 ToolResultMessage。

受保护调用在 ask 前效果为零；同批前序 allow 工具可能已执行，不回滚、不说整轮无副作用。事务/冻结/预览失败也协作取消并固定拒绝，不泄露异常、不执行当前工具或后续兄弟工具。公开 cancel 自身异常时再取消当前执行 task，后续证明不完整即隔离，不能降级允许。

## 4. settle 证明、卡片屏障与 DB 权威收尾

RunResult 末尾新增可选 ParkedOutcome，旧参数前缀兼容。Host 排空 Native 后，使用公开 `session_entries()`、`session.state.active_leaf_id` 和公开树遍历：

- 核对冻结时 anchor 仍在原 active path，原 user→唯一 assistant call ID/name→配对 ToolResult 已持久出现，之后没有新的 user 输入。
- session 不再 running 才能 ready；保存最终 anchor 与 bounded canonical 原始条目 ledger hash。hash 覆盖原始持久条目（含 off-path），不是只比较 park 前 leaf，也不把 metadata/title 变化悄悄忽略。
- 最大 4096 entries / 4 MiB proof serialization；超限/丢文件/错分支/无法核验即 stale，保留 slot 并作废本 route 未发卡片，不读模型来修复参数/历史。
- settle 用 tracked task + shield 排空，多次外部取消也不能让 DB 先关闭。取消/超时/停机不等于主人 deny；原本 commit 的 parked 不被普通 failed/cancelled/final 覆盖。

Worker 的正常、异常、超时、用户取消、关闭分支都以审批 DB 行为权威；不是看模型回复是否包含 pending/SILENT。commit 后 Python 回调失败也能从 DB 恢复 ParkedOutcome，不发第二个普通 final、不把预期 park 当整个 Worker 故障。此前的 Native usage/前序效果不回滚。

存储领取 outbox 加 ready/status/expiry 屏障：request 卡片只有 ready、run=parked、原 channel/route 且未过期才可 claim。即使没有 P6 deadline producer，也不能发送过期卡或未 settle 卡。发送领取复用 P4 的同一持久 UTC 高水位（将原 _clock 原样抽为 observe_clock）：已观察到过期，即使重启/墙钟回拨也不能复活；普通无审批时钟的默认库不创建该 metadata、不读规则/拦截旧工具。另一通道同名 group 不被 quarantine 作废。

## 5. 恢复、屏障与切片中间态

Worker 启动可借用相同 store 的显式 park_runtime；只允许 routed event 模式。Runtime 检查 scope/profile/全部规则库存，拒绝旧非空 reserved pending，以及 P5 尚不支持的 approved_queued/executing/unknown/execution records。默认 disabled 和普通 inspect 的 P4 guard 不变；Service/普通 Dispatcher/查询 Worker/Timers 没有这个显式绑定仍拒绝 inspect。

P5 是 Worker/Host/Dispatcher 的 SDK 接线，不是统一 Service 全套启用：没有 Source 主人命令、query/期限 producer 完整增强装配。既有健康/记忆工具的许可不变，主动/generated/merged 输入仍不获得 M3 人类原文或 M4 蒸馏许可，借用 MemoryRuntime 不变成新的费用许可。

恢复仅核对自己的 SessionManager 索引、canonical 路径/非 symlink 文件、合法 session ID 与 public JsonlSessionStorage.read_all/SessionState。没有准备另一个 Agent、运行旧输入/模型/工具、手写 JSONL 或补造工具结果。Native storage 自己的读取锁/未提交 temp 清理遵循原公共 API，不承诺文件系统零写入。

- 平台 Park + Native 收尾均已确认：校验原 ledger hash，ready 保持，不重发 uncertain/sent。
- 平台已提交、ready 未写，但 Native 收尾完整：只读对齐后补 ready，不重跑输入。
- 平台已提交、Native 收尾缺失或条目变化：stale/卡片 obsolete/slot 保留，不能执行。
- 期限已过：不复活为可发送卡，仍不自动执行或释放 slot。

领取事件和合批均跳过有 slot 的 conversation；start_run 再检查，防 stale claim 绕过。屏障跨 main/patrol。普通输入可持久等候，另一 conversation 继续用**同一个** Worker；默认 new/resume/compact 入站本地拒绝，Host 直接入口也防越过 slot 切换 Native 会话。

批准、拒绝、过期后何时生成结果 event/写 Native CustomEntry/释放 slot，仍由 P6 完成。P4 的两项存储测试随更早的 P5 start/claim 屏障增强：不再假设能在被阻挡会话里开始新的 run；竞争 run 在 slot 出现前预先领取，仍断言 reserve 的唯一槽冲突。原 CAS/唯一槽/跨主巡检限制保留。

## 6. 41 项新离线证据

五份新 test 文件、两份 typed helper/自有进程 fixture：

- 真正 Native prompt→post-hook 最终 wrapper→原子 Park→公开 cancel/drain→ready；一次 Provider 调用、当前 ask/后续兄弟效果=0，Native 原始 call/result 成对，不靠 scripted 文本证明语义。
- 主人未回答时 Worker active=None，原会话输入保留 pending，另一 web conversation 的 Native 回合完成、历史与回复不串。
- 改 nested args/ToolResult 文本、saved executor、复制 Context/旧 RunLease、前序效果不回滚、只有第一项 ask 冻结。
- 四个事务 fault rollback、commit 后异常的 DB 权威、普通 outbox 满仍可保留卡、控制容量满/codec 错误则无半套审批。
- ready 前卡不能 claim，过期及跨重启回拨不能 claim，显式 Fake Dispatcher 只发一次，Runtime 撤销后停新 claim；quarantine 不碰外通道同组。
- 原生清理中 user cancel、timeout、shutdown 都 drain，parked/ready 不被记成失败、不发普通双 final。
- 完整/缺 ready 的只读恢复无 Provider/工具/旧输入重放；公开 Native append 改变 ledger 则 stale，证明失败仍保留 slot。
- 受限 profile、未显式策略、调用前规则丢失、注册冲突、校验/预览异常/改参，均拒绝且不输出 private exception。
- 两个**真实自有子进程**分别在 card 事务中、平台 committed 后/Native result 前 os._exit(75)：前者回滚且 started unknown 不重跑；后者 stale/不发卡/不释放槽。临时合成效果文件不存在，重启 Provider 调用为零。

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_approval_park_p5.py \
  src/tau_personal/tests/test_approval_recovery_p5.py \
  src/tau_personal/tests/test_approval_profile_p5.py \
  src/tau_personal/tests/test_approval_crash_p5.py \
  src/tau_personal/tests/test_approval_boundaries_p5.py
# 41 passed
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 1030 passed
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3277 passed, 2 skipped
PYTHONPATH=src uv run mypy
# 125 native source files
PYTHONPATH=src uv run mypy --strict --exclude '/tests/' src/tau_personal
# 75 personal source files
# 新增 7 份 Python helper/test + 调整的 P4 test strict mypy：8 files
PYTHONPATH=src uv run ruff check src/tau_personal
PYTHONPATH=src uv run ruff format --check src/tau_personal
# 163 files
```

UTC 日志 `/tmp/my-tau-approvals-p5-final-utc.log`；两项 skip 仍是原 Windows/PowerShell updater。完整审阅 staged/unstaged diff、两侧 diff --check；完整差异 `/tmp/my-tau-approvals-p5-reviewed.diff`。未更改平台 V3/memory schema 或 journal 策略。

下一片 P6：主人答案的持久准入/CAS、单次直接 effect、started unknown 不重跑、结果 event + 公开 ExtensionAPI.append_entry 持久回灌、固定通知/期限/slot 释放；P7 再做完整 Mock 多通道集成。解释默认仍无模型，不把批准自动当成记忆外发、人类原文或永久规则。

离线证据不代表真实模型语义、医学/隐私合规、分布式 exactly-once、OS 隔离/完整 DLP 或生产验收。个人包仍源码使用、不自动进入 wheel/scripts；真实配置/数据/模型外发、付费/启停/部署/推送均需另行授权。
