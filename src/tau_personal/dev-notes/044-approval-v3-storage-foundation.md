# 044 — P4：审批 V3 存储基础、严格冻结与关闭边界（离线）

## 结论与授权

基线 `207d58a`；用户明确要求“开始 P4”。继续遵循 [039](039-approvals-and-multichannel-proposal-pending-review.md) 的 D1–D12、逐片离线测试/完整 diff/devnote/独立本地提交流程。P0–P3 不代表审批运行闭环已交付；本片也**不提前启用只有 Park 没有安全 Answer/Effect/Resume 的产品入口**。

**已交付**：V3 平台 schema 和原位短事务升级，空精确规则表、完整上下文不可变冻结/hash、随机短码、槽/版本 CAS、ready/决定/期限的存储原语、分级元数据待办，以及默认关闭/检查连接不可执行的 guard。

**尚未交付**：托管 executor/Host 身份注册、Native 硬停止/settle 证明、原子 Park+输入终结+审批卡、卡片发送 ready 屏障、主人答案/取消 UI、控制队列/通知预留、期限后台 producer、直接工具 effect、结果事件/CustomEntry 回灌、审批槽释放和 unknown 人工处置。P5–P7 后续逐片完成；D7 默认不自动请求模型解释不变。

所有变更仅在 `src/tau_personal/`，未改 Tau core、根 tests/pyproject/上游文档/外部采集器。没有读取或修改真实配置/凭证/平台库/Native 历史/健康数据，没有真实模型或 Telegram 请求、Web listener、服务启停、部署或推送。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 不读、不改、不暂存。子进程仅为测试自己创建的临时 SQLite 竞争/中断进程。

## 1. Schema V3：四表与三个字段，不复制 pending

- `approval_schema.py` 在独立历史 V2 DDL 上定义 V3；新增 `approvals`、`approval_requests`、`approval_executions`、`approval_slots`，共 19 张业务表。
- 原 runs 已有 pending_call/pending_hash，**不重复增加、不重写旧值**；只 ALTER 增加 parked_at、version（正整数，默认 1）、phase（默认 agent）。不重建被 events/runs 自引用的 runs，保留原 ID、全部列、序列和引用。
- approvals 是精确 `(scope_id,tool_name)` 规则；请求只存安全展示/期限/ready/审计元数据，不再复制 args。executions 仅预备 started/outcome/结果关联字段，本片没有执行 API 或执行记录生成器。
- slots 的 `(scope_id,conversation_id)` 主键与 run_id UNIQUE 形成跨 main/patrol 的唯一屏障；全 scope 最多 128 槽由写事务检查。**批准/拒绝/取消/过期不立即释放槽**，要等后续原生结果持久协议完成，不能提前放行新对话。
- immutable trigger 在请求存在后禁止改 runs 的 pending、原实例/conversation/route/native/mode/source/parked_at；无密钥 hash 与 trigger 都不是对恶意 DB writer 的认证/沙箱。

平台仍为 `telegram.sqlite3` / `telegram.lock`、FULL、单连接，保持原 journal_mode；user_version 仍不冒充平台版本。memory.db 的 schema 4/WAL 与原生 JSONL 不迁移、不合库。

### 事务升级

识别已知旧四表/七表 V1、完整 V2 或 V3，拒绝未知/半套/变形约束、缺核心索引/trigger。V1→V2 的原重建/显式列复制步骤继续在同一事务中完成，然后追加 V3；V2→V3 只追加列/表/索引/trigger。最后核验 FK、scope/conversation/slot/ready 元数据，再写 `meta.platform_schema=3`，版本提交在最后。V3 重开只核验，不重写版本，不丢额外 operator triggers。

新增独立 `tests/fixtures/platform_v2.sql`：一次性从已提交 `207d58a` 的历史 DDL 固化，**不是测试时从当前 V3 代码生成**。填充旧 Native 指针/alias、请求/事件、sending outbox、保留 pending 和已删除高水位序列，用逐列/全库逻辑快照证明无损。V2 的五个 fault 阶段、V1 原十个阶段都回滚；真实子进程在 v3:tables 后 os._exit(74)，再次打开由 SQLite 恢复到完整旧 V2，然后可升级。

**未来获独立授权启动新版时，即使主动/审批均关闭，也会升级平台 schema 至 V3**。本轮只操作临时合成库；升级后不能混跑旧二进制，不提供自动降级或业务重放。操作者需持原权威进程锁并另作备份/回退安排。

旧预留非空 pending 仍原样保存，不生成审批单/随机码、不从 Native 历史猜参数。检查库存 `validate_inventory()` 拒绝把这类记录当成可执行审批；普通旧配置不会因为新增空规则表给现有工具加 ask。

## 2. 本地检查 SDK 与产品 guard

`ApprovalStore(platform_store, contracts)` 借用 **同一个 db 对象**，没有第二连接、Provider、Native 或 transport。ToolIdentity 只是可信本地工具名/schema hash/implementation revision/标签元数据，**不是实际 executor 身份证明或已审计 ToolDescriptor**；真正登记/许可/不可替换的 raw executor 由 P5 完成。首批不接受通用 bash/write/edit/MCP 名称，无 wildcard 或模型规则管理工具。

- 新规则表空；已登记工具的本地缺省 policy 为 allow/revision 0，无默认 ask。
- set_rule 精确名称/allow-ask-deny、expected revision CAS，保留递增 revision；unknown/unregistered 不静默 allow，库存与已知合同不匹配会拒绝。
- 所有写入必须有显式 ServiceScope(owner,canonical workspace)，且连接以 `approval_access="inspect"` 打开。旧隐式 scope 不能借检查模式扩权。
- inspect 是**可信本地存储检查/测试**访问，不是运行许可。Service、Worker、Dispatcher、TimerLoop/fire_timer 入口拒绝这种连接，哪怕还没有未决项；不能启动一个半成品审批运行时再往里插 pending。
- 产品 TOML 只接受 `runtime.approvals_enabled=false` 的兼容声明；true 返回固定“审批闭环尚未就绪，不能启用”，非 bool 拒绝，不打开平台库或发送网络请求。不新增实际审批 profile/hook/工具，不隐式继承 memory.owner 或 Bot ID。

默认 disabled 连接若存在 slot、尚未记录完成的 request、执行开始/结果未确认记录、parked/approved_queued/executing_approved/execution_unknown 状态即拒绝启动；Service/独立 Worker 也有检查，不能绕过关闭策略。仅有规则、无存量审批时默认运行仍不读 rules 来拦截工具。回归用 SQLite authorizer 禁止 rules 数据读取，证明旧默认 Agent 仍只做一次普通 FakeProvider 调用、保留 bash/write/edit 工具且不注册 approval 工具。

本片没有取消后自动解除检查的管理 UI；即使本地原语把决定记为 cancelled/denied/expired，槽和待持久结果仍保留，不能宣称现在已经可按关闭模式重启。不要用本片 SDK 在真实库试造未决项，也不提供“删行/关开关绕过”捷径。

## 3. 冻结 envelope 与短码

`approval_freeze.py` 使用严格 JSON、UTF-8、sort_keys/separators/ensure_ascii=False/allow_nan=False 生成不可变字符串；FrozenCall 不在 repr 展示 envelope。最终 arguments 深复制，后续调用者改 nested dict/list 不改变保存调用；verify 每次返回新的解析值，不持有可写原对象引用。

schema_version=1 envelope 覆盖 run_id、scope/route id 与版本、channel instance/conversation、session mode、native_session_id/native_anchor_id、工具名/真实 call ID、args、schema hash/executor revision/policy revision、request_nonce、requested_at/expires_at。route 使用嵌套结构，字段全部进入同一 canonical hash：

```text
SHA256(b'my_tau.approval.v1\0' + canonical_envelope_utf8)
```

不只是 args hash，不做会改变参数意义的 Unicode 归一化。总 envelope 上限 **65536 UTF-8 字节**、最大嵌套深度 32；拒绝非有限数、非字符串 key、不支持的 Python 类型、循环/超深对象、无效 Unicode。raw JSON 解析 helper 额外拒绝重复 key；已经由上游解析成 dict 的重复语法不能凭字典恢复，实际冻结的是最终 effective values。P5 再保证最终 executor/call ID/参数来自全部 hooks 之后，且冻结前落实动态默认值/工具 schema 校验。

短码使用 secrets 独立随机 10 位 Crockford/Base32，不是 digest 前缀；SQLite UNIQUE，加最多 16 次冲突重抽，失败回滚 run/请求/槽/clock。nonce 本片由可信 FreezeContext 提供并校验形态；P5 运行桥需一次随机生成，不在恢复时重建。

Hash/trigger 不能防本机 DB writer 同时改 payload/hash 或安全展示元数据；权限、本机信任、文件保护仍需保留。raw 参数在平台库明文持久保存，不是加密存储/安全擦除/DLP；ToolIdentity 的标签和每请求安全摘要必须由后续受信 descriptor 允许生成，绝不通用截取 args 或异常作摘要。

## 4. CAS/期限：只完成存储原语，不冒充 Park/Effect

reserve 校验运行中 run/version、原 route/native/mode、当前 Native 指针、ask policy/合同 revision/hash、空 pending、唯一槽和容量；同事务冻结 run 与 request/slot。ready 只接受一次版本 CAS 的 anchor/branch hash 元数据。**本片不会读取真实 Native 文件或替调用方生成/验证 settle 证明**：P5 必须先公开 entries 核对 settle，再调用此方法。

决定原语先核对可信逻辑 owner + private principal + approval_answer + 原 route；同 owner 的其它通道也不能仅凭短码批准。再核对 code、版本、ready、完整 frozen hash、合同/策略/schema、当前 Native 指针。第一笔决定赢，后续相反/重复请求不覆盖；只写 approved_queued/denied/cancelled 和有界来源审计，不调模型/工具。

这不是已交付的 `/approve`/`/deny` 网络协议：Source 不接入此 API，source_ref 只是本地 audit，P6 还须接统一 ingress receipts/有界控制队列/ACL、请求 ACK 和 durable outcome。拒绝/取消亦不生成内部 approval event 或释放槽。

期限固定请求 UTC+72h，48h 一次提醒；答案、ready、sweep 都以 now>=expires_at 为不可批准/过期边界，延迟 sweep 不能放宽期限。meta.approval_clock 保留已提交的最大观测 UTC，重启/时钟后退不延长 deadline 或重复提醒；晚到 ready、过期时旧版本决定也先持久过期，不能因 CAS 冲突丢掉高水位后被回拨时间复活。损坏 clock 拒绝，不猜时间。

sweep 每批最多 128，过期优先提醒，只处理 parked/approved_queued，不把已开始 executing/unknown 当成到期可重领。它只是单事务 CAS 并返回 DeadlineAction；P6 再把提醒/终态通知与唯一结果事件放进同一个外层短事务，装配独立期限 producer。**本片不会产生提醒/审批卡/outcome event，也不处理执行、Native 回灌或 slot release。** reserve/ready/decide/sweep 使用原 owner 的短事务；未来外层组合使用 `_write` 时必须让失败传播以整体回滚，不能吞错后提交半套。

## 5. 元数据待办与隐私等级

- `ApprovalStore.waiting(route)` 模型视图仅 SELECT r 编号、工具名/固定标签、status/version/deadline/ready，不 SELECT code、安全效果摘要、pending_call/hash、raw result 或 outbox.text。
- 提供带 approval_view/private/owner/原 route 的 ApprovalActor 才有本地 owner 视图 code/受信安全摘要/标签；视图等级不是模型参数。跨通道/错误 owner/群/缺能力拒绝。
- runtime.waiting 可合并、格式化 r 元数据，仍按可信 route 过滤；默认 t/m 行为不变。模型和当前产品的 r 取消都固定拒绝，不能替主人作拒绝决定。P6 再接主人本地取消及结果协议。
- SQLite authorizer 回归同时禁止 raw pending、outbox.text、safe_result，模型视图还禁止 code/summary/label，证明确实没读而非读完再过滤。主人视图也不读 raw。

实际有新审批存量时，当前产品因关闭 guard 不会启动来显示 r；本片 r 查询用于检查 SDK/未来装配基础，不是已经上线的审批管理 UI。

## 6. 108 项新增离线验收

四个新 test 文件 + 三个 typed helper/子进程/旧 V2 fixture helper，以及独立 V2 SQL：

- 深复制、规范 JSON、Unicode/UTF-8 64 KiB 精确边界、非法类型/非有限/重复 key/循环、各上下文字段 hash 敏感、改 body/hash/空白不返回参数、随机码与冲突。
- 空规则/精确规则 revision CAS、禁通用高危名称、原 native/合同/策略/schema/版本失配、ready CAS、不可变 pending、跨主/巡检唯一槽、128 上限、请求/槽故障整笔回滚。
- 原 owner/private/capability/route/code/hash/ready 限制、重复与相反决定先赢不覆盖、决定后无 execution/outcome event/slot release。
- 48/72 边界、过期优先、一次提醒、答复迟到即过期、重启回拨、晚到 ready/旧版本决定的过期高水位、坏 clock 拒绝。
- 分级/跨 route 元数据视图、SQL authorizer、检查连接禁止驱动运行组件、默认工具和 rules 不拦截、true/非法类型 not-ready、全部未决/unknown/待结果状态关闭拒绝且数据不变。
- 已提交独立 V2 的全部旧行/序列保留、五阶段 fault rollback、unknown/缺表/缺 trigger/slot 篡改拒绝、V3 重开不写版本且保留 operator trigger。
- 真实一次性进程中断升级，以及两个 spawn 进程竞争 approve/deny CAS，只一个版本推进/一个决定，执行记录仍为零。仅对自有测试子进程做超时清理。

P1/P2 的当前版本断言随本片明确更新 2→3；旧原始 schema 指纹、原行/全部序列保护不放宽。旧“没有 approvals 表”改为“新增空规则表且无请求”，仍证明非空旧 reserved pending 未被采用。P0–P3/Memory/只读健康/Collector 等其余回归继续全跑。

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_approval_freeze_p4.py \
  src/tau_personal/tests/test_approval_store_p4.py \
  src/tau_personal/tests/test_approval_migration_p4.py \
  src/tau_personal/tests/test_approval_views_and_guards_p4.py
# 108 passed in 1.91s
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 989 passed in 23.43s
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3236 passed, 2 skipped in 160.16s
PYTHONPATH=src uv run mypy
# 125 native source files
PYTHONPATH=src uv run mypy --strict --exclude '/tests/' src/tau_personal
# 71 personal source files
# 新增 7 份 Python helper/test + 调整的 3 份 P1/P2 测试 strict mypy：10 files
PYTHONPATH=src uv run ruff check src/tau_personal
PYTHONPATH=src uv run ruff format --check src/tau_personal
# 152 files
```

UTC 日志 `/tmp/my-tau-approvals-p4-final-utc.log`，两项 skip 仍是原 Windows/PowerShell updater。完整 staged/unstaged diff 审阅并运行两侧 diff --check；重点复核版本最后提交、历史列/序列、冻结不变性/原上下文、时钟/版本竞态、原 owner 路由、关闭/检查模式、无隐式模型/工具/结果或槽释放。完整差异留 `/tmp/my-tau-approvals-p4-reviewed.diff`。

## 下一步

P5 才接审计托管工具最终 executor、公开取消/drain、结构化 ParkedOutcome、原子输入终结/卡片与 ready 屏障；P6 再做主人答案、直接 effect、结果持久回灌与期限通知/槽释放，P7 完整 Mock 多通道验收。依旧不允许自动执行未知结果、不默认模型解释，不把工具批准自动当成记忆外发或人类原文许可。

离线证明不等于真实模型语义、医学/隐私合规、OS 隔离/完整 DLP、分布式 exactly-once 或生产验收；个人包仍只源码使用，不自动进入上游 wheel/scripts。真实迁移、配置/模型外发、付费、启停/部署/推送均需另行授权。
