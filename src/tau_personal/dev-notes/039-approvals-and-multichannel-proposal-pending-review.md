# 039 — Approvals 硬审批与 Always-On 多通道解耦（已批准，分片实施）

## 0. 方案编写轮次的边界与建议结论

基线：`personal-coding-session` / `5dd16ff`。方案编写轮次只核对源码、参考 Waku 并新增本文；**不改业务代码/配置示例/真实配置，不暂存或提交 Git，不运行模型、测试服务或真实服务，不部署、不推送**。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 不读、不改。

建议先完成原生接口可行性验证，再抽离通道无关状态与装配，最后接入审批。两项增强共享同一平台数据库、事件消费者和投递管线，不各建一套 Agent/history，也不照搬 Waku 的线程服务。

用户随后已批准整体方案及 D1–D12，授权按 P0→P7 离线推进、每片独立测试与本地提交。D7 明确为**默认不自动请求模型解释**：执行本身零模型，结果 event + 原生 CustomEntry 持久化后固定本地通知，解释仅后续主动提问或未来显式选项。其余决策按本文推荐。仍不改真实配置、不请求真实模型、不操作服务、不推送。

下述模块/API/表/配置是**逐片实现的目标**，不是批准后就自动交付的能力。P0 原生验证及局限见 [040](040-approvals-native-feasibility.md)；P1 中立状态/DTO/Protocol 与兼容入口见 [041](041-alwayson-neutral-boundaries.md)，未改变 V1 schema/默认语义。P2 的 V2 迁移与存储路由边界见 [042](042-platform-v2-migration-and-routing.md)；其后不再沿用 P1 的 V1 schema。P3 的 async Source/Sender/Service、默认 Telegram 委托与显式 SDK 路由执行见 [043](043-async-service-sources-and-senders.md)，不提供真实 Web/产品多通道开关，非默认入口仅支持普通 prompt。P4 的 V3 事务迁移、规则/hash/code/CAS/期限/元数据待办与关闭 guard 见 [044](044-approval-v3-storage-foundation.md)；只交付可信本地检查模式，不是产品 Park/Answer/Effect。P5 的受限托管 profile、最终 executor 硬 Park、Native 排空/证明/恢复与 Worker 屏障见 [045](045-native-hard-park-managed-tools.md)，仅显式 SDK binding，尚非完整 Service/审批业务闭环。P6 的独立主人控制、无模型直接 effect、结果 event/Native CustomEntry 回灌、期限/r 取消与 SDK Service 装配见 [046](046-approval-answer-effect-and-native-receipts.md)。P7 完整多通道/共享记忆 Mock 验收见 [047](047-multichannel-memory-and-approval-acceptance.md)：P0–P7 离线 SDK 框架与验收已完成。产品审批 true 仍报尚未就绪；产品 runtime.owner/多通道登记配置、真实审计业务工具和 Web 端点未交付，不能把 SDK 验收当作 TOML 产品开关就绪或真实运行许可。文件名保留 pending-review 作为原审核记录的稳定链接。

关键推荐：

1. `approvals_enabled=false`、`multichannel_enabled=false`；原 Telegram 默认配置和旧 FIFO 路径保持原语义；没有任何现有工具默认 ask。
2. 一个 service scope（逻辑 owner + canonical workspace）、一个平台库/连接 owner、一个 asyncio 执行 Worker；多个 Source/Sender 只负责协议转换与鉴权/投递。
3. 审批只为**显式登记且可安全恢复的托管工具**提供硬执行门；不声称任意编码工具/受信扩展都能透明恢复或被 OS 隔离。
4. 等待审批不占用 Worker；批准后先持久领取执行权，再绕过模型执行冻结调用。执行已开始而结果未知时，绝不自动重跑。
5. 各通道默认分开原生会话、共享被明确配置为相同范围的记忆；不因 owner 相同就把 Telegram 历史塞进 Web。

## 1. 已核对现状与接口差异

### 1.1 my_tau 当前代码，不是原始设计假设

| 位置 | 当前真实情况 | 增强影响 |
| --- | --- | --- |
| `channels/telegram/alwayson_store.py` | AlwaysOnStore 是 ChannelStore 的方法 mixin，借用唯一连接/事务/投递方法；events/timers/runs 在此 | 抽到中立目录，不能只移动文件却继续依赖 Telegram chunks/目标 |
| 同文件 `_SCHEMA` | **runs 已有 pending_call、pending_hash，两者默认空字符串**；没有 approvals 规则表、实际 park/answer/resume 方法 | 补逻辑与新元数据；不得重复 ALTER 同名列 |
| events / runs | source CHECK 与 Python Literal 只支持 telegram/timer；events 唯一键 `(source,external_id)` | web/approval 需要约束、校验与 schema 迁移，不是只加字符串 |
| `channels/telegram/store.py` | 平台库是 `data_dir/telegram.sqlite3`，FULL 同步；并未显式开启 WAL；无平台 schema 版本号；meta.binding 绑定 Bot/user/chat/cwd | 增加独立平台版本和通道绑定；不误用 memory.db 的 schema=4，不擅自改变 journal_mode |
| 同文件 requests/outbox | requests.id 为 Telegram message_id；offset 为全局 update 游标；outbox 没有 channel/target，入库时调用 Telegram chunks；默认 group_key 带 mid | 多通道须扩展入口幂等、游标、路由、分段/分组，保留旧 ID/文本/重试状态 |
| `runtime/worker.py` | 依赖 ChannelStore；仅主/巡检两个 Host 和全局 current/patrol 指针；固定 Telegram ACK、timer 静默 | 路由按 conversation + mode；park 是单独结果，不被普通取消/失败收尾覆盖 |
| `runtime/turn_prompts.py` | 同 source/mode，Telegram 特判，其余按 timer 校验/渲染 | web/approval 要显式 operation/profile 分支；结果解释 SILENT 不能误套仅 timer 的现有规则 |
| `runtime/waiting.py` | t/m 已实现；r 语法预留但明确不支持；格式化也只允许 t/m；不读 outbox.text | 同时补 r 查询/取消/格式化；保持元数据隐私，不照搬 Waku 消息正文预览 |
| `AlwaysOnBinding / RunLease` | 连接同线程、run=running、父任务取消/lease 失效校验 | park 立即使旧 run 能力失效；批准执行使用新的精确单调用能力，不复用失效 lease |
| `Application` | 一个类同时做 Telegram 鉴权/解析/poll、组件装配、sender、监督和关闭；直查有独立队列 | 拆成 façade + adapters + Service；`/watch /health /waiting /memory` 不变成 Agent events |
| `Host / memory` | CodingSession 唯一历史 owner；MemoryRuntime 应用持有；记忆按 owner/workspace；主动主/巡检都跳过自动召回/巩固 | 不借本轮开放主动来源自动记忆；审批结果也不是人类输入 |

方案编写时的测试证据来自 038：personal **728 passed**、全量 **2975 passed / 2 skipped**；历史 Always-On 专项 221 项，Step 5 时 personal 501 项。方案编写轮次未重跑这些测试；后续实际复验结果以实施 devnote 为准，P0 见 040，不把历史数字当新增验收结果。

### 1.2 Waku 参考范围与不照搬项

已读 `alwayson/approvals.py`、`waiting.py`、`worker.py`、`serve.py`，以及 events/runs/outbox/dispatcher、sources/telegram、senders/telegram 和包接口。

借鉴：规则独立、冻结调用与 hash、短码审批单、owner 校验、Park→Answer→Resume、r 待办、72h 过期/提前 24h 一次提醒、Source/Dispatcher/Sender 分工、先停入口再停消费者。

不照搬：

- Waku 的 worker/dispatcher/timers 多线程、每线程连接、HTTP listener、env 隐式配置、MCP/Slack/GitHub 审批策略；本项目保持 asyncio，不加真实 Web 监听。
- Waku 将 claimed 恢复 pending、发送未知可重发的策略；my_tau 已开始执行未知不重跑、sending→uncertain 不重发的边界更严格，必须保留。
- Waku 从参数截取 300 字符作审批描述，以及 waiting 预览 outbox 正文；这些可能泄露凭证、UID/健康/私有地址，不采用。
- Waku 的逐步 conn.commit 不能直接移植成 my_tau 的 park/resolve；平台状态、唯一键和通知/结果事件必须短事务一起提交。
- 工具/消息的幂等键不等于任意外部副作用 exactly-once；不能复制“重跑也只有一次效果”的泛化承诺。

### 1.3 原生 Tau 的硬门控约束（P0 必须验证）

已核对公开 AgentTool / AgentToolResult、ExtensionRuntime 包装、tool_call/tool_result hook、CodingSession.prompt/cancel、agent loop：

- `ToolCallHookEvent` **没有 call_id**；只有名称和参数，不能发明 event.tool_call_id。AgentTool executor 与 ToolExecutionStartEvent 才有 ID。
- tool_call hook 可改参数；前面的 hook 看到的参数未必是最终参数。**冻结/审批必须在托管工具最终 execute 边界，接收全部 hook 后的 effective arguments**。
- 普通 hook block 仅返回工具阻断结果，模型仍可能继续；只说“请 SILENT”不是硬停止。
- `AgentToolResult.terminate=True` 只在整个工具批次全部 opt-in 时抑制后续生成，**不取消同批兄弟工具**，不能单独作为 park 保证。
- 现有 loop 逐个执行工具并检查取消信号。拟通过显式绑定的公开 `CodingSession.cancel()` 发出协作取消，继续消费原生 generator 至 settle/清理；不取消 Worker owner、不改原生私有字段、不悬挂原生流等待人回答。
- park 后同批后续调用必须不再产生效果；原生会记录 pending/aborted 或中断修复结果，审批恢复**不回放**旧工具批次，不伪造/覆盖历史 ToolResultMessage。
- 已经执行的前序工具不能回滚。所谓“立刻释放”是取消并排空原生清理后释放，不承诺零延迟/硬抢占。
- P0 必须证明无后续模型调用/兄弟工具效果；保持当前命名预设与 auto_compact 默认关闭。若特殊资源配置可能在 park 后启动额外摘要，审批 profile 须明确拒绝不支持组合，不静默降级成软审批。

如果公开接口不足以满足此门槛，暂停该片并带证据重新评审，**不以修改 tau_agent/tau_coding 或复制会话协议兜底**。

## 2. 目标模块边界

```text
src/tau_personal/
  alwayson/
    models.py             # Principal/Conversation/Route/Event/Delivery/Approval DTO
    store.py              # 平台唯一连接 owner、版本迁移/短事务
    events.py / outbox.py  # 通道中立准入、claim、结果/投递状态
    approvals.py          # 规则、冻结/hash、decision/effect CAS、期限与结构化待办
    ports.py              # Source / Sender / Codec / Ingress / ToolDescriptor Protocol
  application/
    service.py            # 单事件循环装配、监督、资源借用和反向关闭
    config.py             # 兼容旧 load_config，显式新开关/逻辑范围
  channels/telegram/
    source.py             # 原鉴权、suffix/命令、long poll/游标、更新解析
    sender.py             # 原 TelegramClient、分段与发送错误映射
    app.py / store.py / alwayson_store.py  # 过渡 façade/re-export，同一权威实例
  runtime/
    worker.py / timers.py / waiting.py / turn_prompts.py
    approvals_runtime.py  # 原生 tool/Host 薄桥、单调用执行能力、无模型直接执行
    tool_registry.py      # 仅托管可审批工具的身份/版本/原始 executor/安全摘要
  extensions/approvals_tools.py # 显式 binding + 原生 hooks/托管工具包装，无 UI 同步等待
  memory/                 # 不迁移、不合库，仍为结构化独立 WAL 服务
  tests/                  # Fake web Source/Sender 仅在此，不提供 HTTP 实现
```

兼容 façade 不保留第二套业务实现：旧 import/Application 构造入口、公开 start/handle/send_one/aclose、旧测试使用的 store 访问接口逐步委托相同对象；不得开另一个 SQLite 连接来“模拟兼容”。应用层控制生命周期，core 状态层不 import Telegram/transport/UI；Native 适配保留在 runtime。

## 3. Scope、标识与 Source/Sender 契约

### 3.1 三种身份不混为一谈

- **service scope**：一个逻辑 owner + canonical workspace，平台根/进程锁显式配置；首版每平台库只服务一个 scope。
- **channel instance**：`telegram:primary`；未来 `web:local`，规范为小写注册类型 + 受限实例名，不包含 Token/URL/UID。同类型不同实例不能共用幂等命名空间。
- **conversation**：scope 下稳定不透明 ID，绑定 channel instance + 可信 peer/thread 路由；默认通道隔离原生历史。same owner 不等于 same conversation。

平台 scope 无现成 owner 字段：建议新增可选 `runtime.owner`。新多通道/审批模式必须显式指定；若已有明确 memory.owner，可显式约定继承并严格核验二者一致。旧 Telegram-only 配置无需新增字段，继续按旧绑定走兼容单通道身份，**不把 Bot ID 自动变成 memory.owner**。该过渡身份不能自动加 Web/审批权限，需用户显式绑定。

所有通道的 MemoryRuntime 采用同一显式 memory.root/owner/canonical workspace；不同 data_dir/channel ID 不改变记忆库。旧配置、记忆默认开关、规则确认与辅助费用许可不改。

### 3.2 建议接口（类型轮廓，不是现有 API）

- `Source.prepare()`：校验配置/协议身份，返回可信绑定与能力；不接收业务、不触发模型。Telegram 保留 getMe/webhook 检查先于状态使用。
- `Source.run(ingress)` / `stop_receiving()` / `aclose()`：async，注册到受监督 Task；只提交已鉴权的入站对象，不直接调 Agent/Tool/Sender。
- `Ingress.accept(VerifiedInbound)`：一次短事务完成同源去重与准入，返回 accepted/duplicate/conflict/rejected 的结构化回执。普通 prompt→events；本地命令→独立控制/查询队列；审批答案→本地 decision，不混进 3 秒合批。
- `ChannelCodec.prepare(message, trusted_route)`：纯函数，无网络/DB，产有界 wire parts。Telegram 完全沿用纯文本、UTF-16 3500/最多 10 段、无预览/重定向等原约束。
- `Sender.send(Delivery)`：async，只投递已领取的本通道 outbox 分段，返回 sent/refused/retry_after/uncertain/fatal 固定 DTO；不重新生成回复/调用模型。
- `Dispatcher`：唯一 outbox claim owner，调用对应 Sender 并更新状态；可串行发送以先保留顺序，后续独立评审并发。缺失 Sender/无效路由不得改投 Telegram，也不得阻塞其它通道所有投递。

Source 的 principal/capabilities 由受信 adapter 生成，不能信任 payload 中的 owner/private/source='approval'/reply_to。Fake web 使用合成受信映射；真实 Web 将来需单独设计会话鉴权、CSRF/重放/限流，不以此假接口宣称已有安全 HTTP 端。

### 3.3 路由、幂等与通道兼容

- Telegram 仍以 message_id 跨普通消息/直查/管理命令去重，update_id 仅作 poll 游标；不照搬 Waku 改成 update_id 而破坏旧 ledger。
- 新入口键为 `(channel_instance,external_id)`，digest 包含规范化操作/正文及版本。默认 Telegram 兼容 ledger 与旧 requests **同事务**衔接，不能让 /cancel、审批答案、普通事件分别占一套可重复执行的编号。本地 ControlJob 也须携带结构化 RequestRef，而非把 Web external_id 强转整数占用 legacy requests；查询/写记忆未知仍不自动重做。
- 旧 offset 搬到 default Telegram 的 cursor，兼容属性继续读写同一值；其它 Source 独立 cursor。游标与已持久准入的先后顺序保持旧语义，不声称当前有跨原生事务。
- batch 只合并同 scope/conversation/channel instance/mode 的连续普通文本，保留 3 秒、首条+8 条/16000 字符与命令/timer 屏障；审批答案/结果永不合批。
- 原生路由由 `(conversation_id,mode)` 定位 native_id。默认 Telegram 的 current/patrol/session_numbers 原值原号保留；空路由必须 fresh=True，不选其它通道最近历史。
- timer 保存创建它的 conversation 和 reply route；审批保存原 conversation/native_id/route。**不根据最近到达消息推断通知目标**。
- /session、/resume 按会话可见路由过滤，不能借全局短编号切入其它通道历史；跨通道共享同一 conversation 另行显式配置，首版不默认开放。
- Worker 仍单 owner 串行，按可执行 conversation 领取，跳过被 park 阻塞的会话，避免全局队头阻塞。Host 缓存有界（建议最多 4 个会话/其 main/patrol，具体限额待定）；evict 只关闭已 settle Host，不丢 native_id/审批，不后台拿着旧 ExtensionContext。

## 4. 数据库迁移：有效老库原位无损升级

### 4.1 版本与所有权

保留物理文件名 `data_dir/telegram.sqlite3`，中立类不要求中立文件名；不复制/合并真实平台库，不迁移 memory.db 或原生 JSONL。默认继续使用原 `telegram.lock` 权威锁名，避免新 service.lock 与旧进程锁互不排斥。Memory 的跨前端共享不意味着可让两个 Worker 同时拥有同一个平台库。

引入 `meta.platform_schema`：无键且识别为合法旧 schema 视为 V1，V2 为通道化，V3 为审批。Memory 的 schema 4 独立。首次版本化必须检查旧表/列/索引与绑定，不能把未知库当新库。

升级在未来获得操作许可、单 owner 持锁且无旧进程使用时执行；本轮不打开真实库。先核验原 Bot/user/chat/canonical cwd 与旧 binding，再做 `BEGIN IMMEDIATE` 的完整迁移、计数/约束/FK 检查、最后写版本并 COMMIT；异常整体回滚。连接策略保留 FULL，初片不暗改老库 journal_mode；平台 WAL 是否另开列为待定，不混淆为当前已用 WAL。

### 4.2 V2 拟议变化

| 表/对象 | 变化与保留规则 |
| --- | --- |
| service_scope / channel_bindings | 单库 scope 绑定；实例类型、可信 principal 映射/路由绑定与绑定版本；不存 transport 凭证；旧 meta.binding 保留作为兼容证据 |
| conversations / reply_routes | scope/实例/peer 关联与不透明路由 ID；route 仅引用注册 Sender 可投递的受信目标，不是任意 URL |
| native_routes / native_sessions | `(conversation_id,mode)` 当前 native_id 指针；另保留 native_id→conversation 的历史归属，防轮换后跨通道 resume。回填旧 current/patrol/alias，保留原 session_numbers/序列；不读取原生历史来猜旧 run 会话，审批屏障仍由 V3 approval_slots 持有 |
| source_cursors | instance_id 主键、opaque cursor/version；旧 offset 回填 default Telegram 并保留兼容读写 |
| ingress_receipts | `(instance_id,external_id)` 主键、digest/digest_version、operation/status/关联 event；默认 TG 与 requests 兼容事务；非 Telegram 不写入整数 message_id PK |
| events | 保留全部 id/时间/payload/status，增加 conversation_id/origin_instance/route_id/可选 parent_run_id；source CHECK 扩展 web/approval，唯一键改 `(source,origin_instance,external_id)` |
| runs | 保留全部 id/event_ids/pending_call/pending_hash/状态，增加 conversation_id/native_session_id/route_id/parent_run_id；source 扩展，不能靠用户 payload 伪造绑定 |
| timers | 原规则/ID/发生点幂等键不变，补 conversation_id/route_id；旧记录全部绑定原 Telegram 默认会话 |
| outbox | 保留 id/group_key/part/text/status/attempts/not_before，补 channel_instance/route_id/format 与可选结构化安全卡片字段；唯一键为 `(channel_instance,group_key,part)`，查询分段顺序/整组取消必须同样加实例边界 |

SQLite 不能直接 ALTER CHECK/唯一约束，events/runs/outbox 必须按需要重建临时表、显式列复制、重建索引、保留 ID/序列再切换；不使用 SELECT * 假设新增列顺序。迁移原 pending outbox 的 text/part/status 原样复制，不重新分段或重新生成，sending 仍由恢复变 uncertain，不能复活 sent/failed/obsolete/cancelled。

旧 default Telegram 的 `mid:ack/final/progress` key 保留；新通道 keys 命名空间化，默认 TG façade 的旧查询可继续工作。waiting 分组不能只 GROUP BY group_key 后混入另一通道。

### 4.3 V3 拟议审批结构

保留/使用 runs 已有 pending_call/pending_hash，补公开检索需要的字段（已有则不重复添加），其它元数据不塞进可变 JSON：

```text
approvals                         # 规则，不是待审批调用
  (scope_id,tool_name) PRIMARY KEY # 首版精确名称，不支持 wildcard/模型设策略
  mode IN (allow,ask,deny), revision, created_at, updated_at

runs 扩展
  parked_at, version              # 原 pending_call/hash 继续存在且冻结后不改
  phase                          # 默认 agent；approval 子 run 的记录/解释进度
  status 新增 parked / approved_queued / executing_approved /
              denied / expired / cancelled / tampered / stale / execution_unknown
  # 原 running/done/failed 语义不变；合法状态用迁移/方法校验保证

approval_requests
  run_id PRIMARY KEY REFERENCES runs(id)
  scope_id, conversation_id, code UNIQUE,
  tool_name, safe_summary, requested_at, remind_at, expires_at,
  ready_at NULL, settled_native_anchor NULL, settled_branch_hash NULL,
  reminded_at NULL, decided_at NULL, decision NULL, decided_by_ref NULL,
  decision_source_ref NULL
  # 不再复制 args；状态以 runs 为唯一权威，以上是索引/审计元数据

approval_executions
  run_id PRIMARY KEY REFERENCES runs(id), pending_hash,
  attempt_id UNIQUE, executor_revision, started_at, ended_at NULL,
  outcome_code NULL, safe_result NULL, result_hash NULL,
  outcome_event_id UNIQUE NULL
  # 是否已进入副作用边界的证据；并非可到期抢占的分布式租约

approval_slots
  (scope_id,conversation_id) PRIMARY KEY, run_id UNIQUE REFERENCES runs(id)
  # 一条跨 main/patrol 的审批屏障；只有安全完成/明确处置才释放
```

索引：rules scope/tool、runs status/id、requests scope/deadline、code 唯一、结果 event 的唯一 external_id。**每 conversation 至多一个未决审批**由 approval_slots 唯一键保证，覆盖 parked/approved_queued/executing/unknown 及等待原生结果回灌的阶段；不试图用跨表的 partial-index 条件猜结果事件是否完成。TTL/提醒时间、随机 code 和输入 hash 一次固化。

迁移合法旧库的 pending 两列通常均空。不盲目采用发现的非空预留调用或给它生成审批单：原样保留并隔离为需核对数据，不自动执行；未知/损坏形态拒绝启用审批。未知新版本拒绝启动，不自动降级。升级是向上兼容，不保证旧二进制可安全读写新库；回退须另评审，不反向重放任务。

## 5. Approvals：策略、工具契约与 hash

### 5.1 开关与策略

拟加 `runtime.approvals_enabled=false`，true 必须同时 alwayson_enabled=true、有显式 service owner 和可回答的受信私有审批路由。false 不安装审批 hook、不读取规则来拦截现有工具、不产生卡片/提醒/默认 ask。

- 初始规则表为空；现有 watch/health/memory/scheduling/coding 行为不因本设计被自动改为 ask。
- 首版只接受精确工具名的 allow/ask/deny，由 owner 本地管理/显式 SDK 配置改变，模型无策略修改工具；默认不支持“批准一次后永远允许”、环境变量 wildcard 或自动学习规则。
- 可审批工具必须有 ToolDescriptor：工具名、参数 schema/纯校验、implementation revision、原始执行器、效果说明/安全预览、结果入模过滤、执行期限和幂等/查证契约。最终执行包装接收 call_id/effective args。
- 规则指向不可恢复、未注册或不在 Host 许可集合内的工具，启用时拒绝，不 fail-open。新高危工具必须显式登记策略/能力后才暴露，不为它猜默认 ask 或悄悄 allow。
- 现有 bash/write/edit、外部扩展、MCP 不在首版通用恢复承诺内。要让其 ask，须另做具体 descriptor/版本/工作区与副作用契约，不自动给健康白名单加写工具。
- 首版审批 profile 限于审计过的 managed tools，需核对注册顺序、重名诊断及实际许可集合；外部/项目扩展与重名覆盖不能证明受控时拒绝该组合，不读取 runtime 私有注册字典来猜 owner。Native 当前扩展工具同名 first-wins，且可覆盖内置同名工具，不能只凭工具名字/参数 schema 相同认定实现相同。
- 硬审批仅保证受支持工具通过本框架执行边界前必须有授权；受信 Python 扩展/coding 工具仍有宿主权限，这不是 OS 沙箱，不能防其自行绕过。

### 5.2 冻结参数与完整性

`pending_call` 建议采用不可变、带版本的 envelope：

```text
schema_version, request_nonce, run_id, scope_id, conversation_id,
native_session_id, native_anchor_id, origin_route_id,
tool_name, tool_call_id, args, tool_schema_hash, executor_revision,
policy_revision, requested_at, expires_at
```

args 为最终参数的深复制：严格 JSON、拒绝非有限值/不支持类型/超限/重复 JSON key；规范序列化 `sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False`，UTF-8，建议总上限 64 KiB。动态默认值在冻结前落实，不在批准后重猜；不对正文做会改变参数意义的 Unicode 归一化。

建议 `pending_hash = SHA256(b'my_tau.approval.v1\0' + canonical_envelope_bytes)`，同时绑定工具参数、范围、原会话、实现与期限，而不只 hash args。其语义由 envelope.schema_version 标识；若用户希望严格采用 Waku 的 name+args hash，可另存 call_digest，不能用它替代上下文绑定。

短码建议每请求独立随机 10 位 Crockford/Base32、唯一冲突重抽，不直接取 digest 前八位：相同调用的不同请求不能共享答案。短码不是身份认证。Hash 是完整性校验，**没有密钥的 SHA-256 不能防本机 DB 写入者同时改 payload 与 hash**；权限/绑定校验、0600/0700 与本机信任边界仍必需。

审批单只含 r 编号、随机码、可信工具标签、经过 descriptor 允许的效果/目标摘要、到期时刻及 approve/deny 用法；不通用 dump args/截取前 300 字、异常正文、Token、UID/MAC/私有 URL。没有足够安全且有意义的效果预览就不支持该工具审批，不让 owner 盲批一个不可解释 hash。

## 6. Park → Answer → Effect → Resume

### 6.1 Park：先落库，再结束原生本轮

1. 最终托管 executor 入口核对活跃 run/范围/会话和工具许可，策略 allow 正常执行，deny 返回固定拒绝；ask 进入短事务。
2. 事务校验 run=running/版本、conversation 无其它未决；写冻结 pending_call/hash、requests 元数据、run=parked、原输入 events 终结且清正文、唯一审批卡 outbox；作废本轮未发送进度。不把 park 伪装成 timer SILENT。
3. COMMIT 后，本轮所有旧 RunLease 立即因 status 不再 running 而失效；调用绑定的公开 session.cancel，返回框架 pending 结果并 drain Native generator。兄弟工具未执行，不再继续问模型；不保留 tool-call 栈等人回复。
4. 通过公开原始 entries 对齐已持久化的用户/assistant tool-call/call_id 与预期 park/中断收尾，写 ready_at、settled_native_anchor/branch hash 后才允许卡片进入实际发送/答案领取。park 时工具执行中的 state 不保证就是最终持久分支；不能把未 settle 的 leaf 当恢复锚点，也不能要求恢复 leaf 等于 park 之前的 leaf。卡片虽已事务入 outbox，Dispatcher 对其有 ready 元数据屏障；预备态错码/答案只固定报告未就绪，不猜已经安全。
5. Host/Worker 在正常返回、用户取消、超时、停机各收尾分支均先以 DB + 结构化 ParkedOutcome 对齐权威状态，跳过普通 cancelled/failed/final 收尾，不覆盖 parked、不因预期 park 停掉整个 Service。`/cancel` 与 park 竞争不等于 owner 拒绝审批；需 r/deny 才结束待批项。释放 Worker 后其它 conversation 可继续。

若事务失败，受保护工具不得执行；若提交后进程崩溃，恢复 parked/卡片，不重跑输入。若 Native 落盘与平台事务之间中断，恢复只核对公开原始条目/锚点；无法确认则 stale/需核对，不伪造历史。

同批工具可能已执行过前序调用：不回滚、不宣称整个 run 无副作用；只对当前被 park 的调用保证尚未进入其效果边界。

### 6.2 等待期间与本地管理

一个 conversation 只挂一个审批槽；新普通输入持久排队且不能越过该槽，但其它会话/timers 可执行。对该会话的 new/resume/compact 默认提示先解决 r 项，防止恢复到另一个原生上下文；本地 `/watch /health /waiting /memory` 和审批答案继续走独立控制路径。

输入队列满/普通 outbox 积压不能使 deny/cancel 永远进不来：提供有界控制配额与单独唤醒，建议全 scope 最多 128 个未决、每项至多 request/remind/terminal 三类通知；控制配额不是无限数据库容量。对新 ask 无法保留审批卡容量时不执行并固定拒绝，不产生无法通知的可执行 parked 项。

`/waiting` 加 rN、工具标签/安全摘要/期限/状态，不 SELECT pending_call 或 outbox.text；SQL authorizer 回归证明没有把 raw args/健康直查结果偷渡给模型。查询必须按可信 actor 的 scope/route/approval_view 权限过滤；统一视图不等于把其它通道的审批全部暴露。模型侧 list_waiting 对 r 项仅给编号/固定标签/状态/期限，不给短码、参数或效果摘要；owner 本地视图才按许可展示安全摘要/短码，视图等级由调用方决定而不是模型参数。

格式化/本地取消同时支持 r。owner-only `/waiting cancel rN` 在效果未 started 时 CAS 取消、作废未发卡片/提醒并写原会话结果事件；模型侧 cancel_waiting 对 r 固定要求主人直命令，不让模型伪造 owner 拒绝，原 t/m 行为保持。m 只取消消息，不等于取消 r；t 不等于回滚已开始执行。

### 6.3 Answer：只记录决定，不让 Source 调工具或模型

建议接受 `/approve CODE`、`/deny CODE`（支持本 Bot suffix），以及整条精确匹配 `批准 CODE`/`拒绝 CODE`。裸 yes/no 不隐式批准；其它自然语言不猜。已识别但无效/过期/错码请求本地返回固定提示，不交模型补猜审批。

先验证非 bot/私有 owner 与 scope/approval_answer 能力，再查短码；同一 owner 在另一通道是否可回答须显式 ACL（建议首版仅原审批私有路由）。不可凭 payload.owner/private、转发文本或 source='approval' 绕过身份。

事务内核对状态/ready/版本/期限、完整 hash、native/session/route、descriptor/schema/权限仍有效，记录决定与入站幂等；批准转 approved_queued，拒绝转 denied 并生成原会话唯一结果事件。重复/双击/相反决定/approve 与 cancel/expiry 竞态只有一个 CAS 赢，后者返回既有状态，不覆盖。

ACK 仅表示“决定已接收/待执行”，不是“工具已完成”。接受答案本身不调用模型；批准的原样执行由唯一 Worker 的下一可用槽处理，繁忙时先回 ACK，不在 Source/control queue 中并发执行。

### 6.4 Effect：绕过模型，直接执行保存调用

Worker 领取 approved_queued，**再次**核验 hash、deadline、原路由/原生会话及已 settle 分支证明（没有新增不相关输入/换支）、实现/schema、资源许可；用公开 prepare/adopt 选定原 native_id，不能取当前最近会话或跨主/巡检指针。变化则 stale/tampered，要求重新发起，不调用模型“修复”参数。

先一笔事务写 executing_approved + approval_executions.started，再在事务外获取一次性的 ApprovalExecutionLease，调用 descriptor 的原始执行器，传保存的 tool_call_id 与 args，附稳定 effect_key（run/hash/attempt）。该能力只匹配这一个调用、这个任务和本次状态；正常退出/取消立刻失效，不继承旧 parked RunLease，也不成为任意工具的免审批票。

不从模型重新生成/补齐参数，不通过 native continue_ 回放旧批次，不盲调已失效闭包或把公开 session.tools 中再次包装的工具当“已批准 bypass”。descriptor 必须具备无改写的校验和明确实现版本；底层业务的路径/ETag/CAS/目标权限检查仍执行，批准不豁免它们。

执行成功/确定拒绝时，把固定 outcome_code、descriptor 筛过的有界安全结果（建议入模不超过 8000 字符；无安全映射仅状态）与唯一 source='approval' 事件在同一平台事务提交，再关闭效果状态。原始输出/异常不通用入模或发到其它通道；结果摘要不自动写 Memory。

### 6.5 Resume：回到原会话，不重执行工具

内部 event 由 core 独占生成：`source='approval'`、external_id=`approval:<run>:outcome`、parent_run、原 conversation/native_id/route、不可被外部 Source 指定。Worker 不合批。Native 的 prompt.source 仅接受 interactive/extension，**不能把平台 source='approval' 直接传给它**。

先用该会话托管 Extension 的公开 async `append_entry('approval_result', safe_result_record)` 保存带稳定 outcome key/hash 的原生 CustomEntry，随后公开 entries 核对并记录回灌进度；不直接追加 JSONL、不复制造假的 ToolResultMessage。若启用模型解释，再由 public `CodingSession.prompt(...,source='extension',custom_type='approval_result')` 加入固定结果上下文，属于关联父 run 的新解释 run，而非重置父输入 events。

结果子 run 的 phase 明确分为 approval_recording → approval_recorded → approval_explaining → 完成：recorded 在公开条目核验后写入；explaining 必须在第一次模型调用前提交。无解释模式在 recorded 后原子完成事件/固定通知/释放 slot；有解释模式不能先把事件 done 再无记录调模型。记录阶段崩溃仅做稳定 key/hash 对齐；recorded 可继续尚未开始的解释，explaining 中断则解释 unknown，不自动重试。效果已知、原生记录已确认时，可报告解释未确认并释放会话槽，不把它误标成工具 execution_unknown。

注意 `send_custom_message(trigger_turn=False)` 当前只是内存 follow-up 队列，**不是持久化结果证明**，不能以它完成无模型回灌；CustomEntry 本身也不等于模型已读到正文。Native append 与平台回执之间崩溃可按稳定 outcome key/hash 只读对齐，查不清即报告未确认，不重跑 effect。

**已确认默认不自动解释，只做持久回灌和固定本地通知**。若未来显式开启结果解释，须采用**所有工具禁用**的个人审批 profile（由公开配置/managed tool_call hook 实施），允许模型只解释已经确定的结果/选择 SILENT。不能把 approval source 当作全局免批权限；若尝试工具，硬阻断并结束，不制造新 ask 循环。直接 effect 阶段仍是无模型；可选的结果解释才产生主模型费用，通知与解释不重复发送。

D7 已确认默认不请求这一结果解释模型调用；即使不开解释，也必须持久记录结果 event、原生 CustomEntry 与原会话关联并返回固定本地通知，不能省略完成证据。Native JSONL 的写入与平台 DB 不原子：结果解释若已开始而中断，不能为“补原生显示”重跑 effect/自动重跑模型，报告已执行但回灌未确认。

### 6.6 提醒、过期、关闭与未知

建议默认等待 72h，在 48h 一次提醒，到期自动 expired；使用 UTC 截止时刻，不因提醒/重启延长。答案与效果 claim 都检查 now>=expires_at 即不可执行，延迟 sweep 不放宽期限。

复用 TimerLoop 的时钟/唤醒框架作独立于 Agent 的审批期限 sweep（可作为同一个 deadline producer 的另一类任务）；不把提醒绑定在忙碌 Worker.step。每次最多 128 项、clear-before-read、防忙循环；过期优先于提醒，通知/event 各有唯一键，一笔事务更新 reminded/expired 与 outbox/event。恢复时过期只出终态，不追发过时提醒风暴，不产生模型或工具调用。

| 故障点 | 恢复规则 |
| --- | --- |
| park 前事务未提交 | 不执行受保护工具；原 Native run 未确认按既有规则保守失败，不重跑 |
| parked 已提交、卡片未发 | 有 ready 证明则恢复存量 parked 与 pending 卡；若尚无 ready，先只读对齐原生持久条目，不能确认则 stale/作废卡，不重新跑原输入 |
| 答案批准已提交，effect 尚未 started | 确知未执行，可在仍启用/有效/未过期时重新领取 |
| effect started 后崩溃/取消/超时、未持久结果 | execution_unknown；绝不自动重试或到期接管；工具支持的外部查证/幂等另评审 |
| 结果已提交，approval event 尚 pending | 只处理结果事件，不再次执行工具 |
| 结果解释模型已开始但中断 | 不自动重跑解释，更不重跑 effect；保留本地执行结果和未确认解释状态 |
| sender sending 中断 | uncertain，不重发；不得因审批单/结果投递未知重新执行业务 |

Hash/CAS 不能跨 SQLite、Native JSONL、远端 API/文件系统做分布式原子提交。请求开始前记录不是效果成功证明；工具必须声明自己的幂等/查证能力，不宣称任意高危操作 exactly-once。

关闭审批开关对存量未决项的安全处理已确认（D9）：有未决/执行未知时阻止以“完全关闭”配置启动，先用已授权管理路径取消确知未执行项/核对未知项；不能关开关就把旧挂起调用当正常 allow 执行。**默认关闭且无历史审批的新/旧库不受此限制，工具行为不变**。这不等于批准本轮操作真实配置或清理真实审批。

## 7. Service 装配与反向停机

启动：校验配置/Scope/Source 绑定→持权威进程锁→开平台库并迁移/恢复→开共享 MemoryRuntime→注册 descriptor/本地命令/恢复路由→建立 Worker/Timers/审批期限/Dispatcher→最后放开各 Source 入站。失败逆序清理所有已启动对象，不偷偷只跑半套；所有长期 Task 受监督，异常触发共同有序停机，不自动重启。

关闭顺序固定：

1. 全部 Source 关闭 admission、停止并 join 入站/控制解析；收紧 capability，晚到 callback 不能写已关闭 DB。
2. 停 Timers/审批期限 producer，join，停止产生新 events/提醒。
3. Worker 停新 claim，排空**已开始操作的清理**；已知未执行持久事件保留/退回 pending。先处理活动 effect 的已知结果或 unknown，再关各原生 Host 与查询线程；不重跑所有 pending 来声称“排空”。
4. Sender/Dispatcher 停新 claim，清理在途发送；不明发送转 uncertain，pending 留库，不承诺全量发完。
5. MemoryRuntime 自有线程/辅助任务 drain 后关 memory DB，最后关平台 DB，释放锁；借用 Provider/transport 在所有使用者退出后由其 owner 关闭。

为 Telegram 默认兼容，shutdown grace 建议默认 0（沿用当前取消后等待清理），可选正数是新行为需显式许可；不能默认在停机时额外跑完队列而增加付费/副作用。未来若要求正常退出尽量完成当前执行，可设置有界 grace，超时取消也不是回滚/未计费证明。不强杀线程/进程、不留未 join Task 后关闭 DB。

Collector 仍由现有独立授权/监督外层拥有，不 import 外部采集器、不把 stop/start 放进审批恢复。`/cancel` 保留只取消当前 Agent 操作的语义；parked 要用 r 待办或 deny，不能误停采集器。

## 8. 与 alwayson_enabled / Memory 的交互矩阵

| 开关组合 | 行为 |
| --- | --- |
| alwayson=false, approvals=false, multichannel=false | 原 Telegram FIFO/本地命令/发送语义，默认路径；不注册审批工具/拦截，不启后台审批任务 |
| alwayson=true, approvals=false, multichannel=false | 现有定时/双路由/事件行为，按新中立装配委托；不自动创建任务 |
| approvals=true, alwayson=false | 配置错误，启动前拒绝；不在 legacy FIFO 偷开无法恢复的 park |
| multichannel=true, alwayson=false | 首版拒绝；legacy Job/message_id 仍仅兼容 Telegram，避免两套执行队列 |
| 两增强开启且 alwayson=true | 一个 core Service，注册的 Source/Sender、多 conversation、公用 Timers/Approvals/Worker |
| memory=false | 两增强均可独立使用，不创建 memory.db |
| memory=true | 相同显式 root/owner/workspace 借用同一 MemoryRuntime；跨进程仍由独立 memory WAL 协调 |

`multichannel_enabled=false` 不妨碍内部结构解耦，只限制新增实例注册；默认只内置 Telegram。Fake web 通过显式测试/SDK registry 注入，无 port/listen/socket、无真实 HTTP/WS。真实 Web 配置即使被要求开启，也应报告“未实现”，不是静默监听。

保持 M3/M4 边界：主动主/巡检、合批、timer、approval outcome 均不授予可信“当前人类原文”能力，不新增历史回填/自动召回/蒸馏许可；显式 memory 工具仍按原契约，规则候选确认和按版本召回授权不由“批准一个工具”自动扩权。审批内容/结果不是学到的规则。

本片不顺带修复其它历史问题（如 /watch 当前运行过滤）；但逐片回归必须覆盖既有 728 项，包括 M1–M5 以及只读健康模式白名单。

## 9. 已批准的分片实施与离线验收

每片：先明确最小变更→临时数据/FakeProvider/MockTransport/假时钟测试→个人目录全量与关联原生测试→native mypy + personal strict mypy、Ruff/format、完整 diff→devnote→**独立本地提交**。推送/真实运行均另授权。首次实现前复核那时 HEAD，不依赖本文测试数字固定不变。中间提交也必须安全：审批闭环尚未齐备时，产品入口对 approvals_enabled=true 明确报“尚未就绪”，不能让用户开启只有 park 没有 answer 的版本；测试用显式合成 binding 验证单片。P6/P7 验证完成后才标记可选能力就绪，仍不等于真实启用许可。

| 片 | 最小交付 | 本片必须新增的离线证据 |
| --- | --- | --- |
| P0 原生可行性 | 只加合成工具/API 契约测试与必要个人桥接原型 | 最终参数与真实 call_id；ask 前效果=0；park 后不再请求模型、同批后续工具效果=0；原生合法 settle；Worker 能处理另一会话；失败则停下重审 |
| P1 中立边界 | 抽 AlwaysOnStore/DTO/Protocol，不改 schema/默认行为；兼容 re-export | 旧 import/构造/事务/ACK/outbox/chunks/默认关闭完全回归；单连接、无 Telegram core 依赖循环 |
| P2 平台 V2 | 版本迁移、实例/cursor/幂等/route/native route | 旧 4 表库/当前 7 表库、新库、损坏/未知版本；全状态/ID/文本/序列保留、迁移故障回滚/重入；不同 Source 同 external_id 不冲突；错绑定不能迁移 |
| P3 Source/Sender/Service | Telegram 拆分与中立装配，默认单源单发 | owner/private/date/suffix、所有命令、3 秒合批/回压/元数据 waiting；429 与 uncertain；启动故障/关闭顺序/取消与线程 drain；不开 Web、不改 Collector 许可 |
| P4 审批 V3 基础 | 空规则表、规范 hash/code、CAS、期限/待办结构，无默认 ask | 规则默认无副作用；deadline 边界与时钟后退、hash/上下文篡改、code 冲突、唯一未决；元数据视图拒读 raw pending/outbox；关闭/存量策略 |
| P5 硬 Park | 托管工具最终包装、ParkedOutcome、原生取消/Worker 释放 | 原子 park+卡片+事件终结；park/Native 落盘各崩溃点；未获批效果=0；兄弟调用/旧 lease/copy context 被拒；不误记失败、不发双 final、不等待主人占 owner |
| P6 Answer/Effect/Resume | owner 控制命令、精确直接执行、结果 event、提醒过期、r 取消 | 同意/拒绝/超时/过期/错 owner/群/错 hash；重复与竞争、approved_queued 安全恢复、started unknown 不重跑；执行无模型重生成参数；原会话回灌/只读解释、错误结果脱敏；停机在途效果未知 |
| P7 多通道 E2E | 同服务注册 Mock web Source/Sender + Mock Telegram | 一 Worker/Timers/Approvals/平台库，同 owner/workspace 记忆；不同通道同 external_id 各执行一次，同源重复只一次；默认历史隔离；web 提交任务→定时→ask→按 ACL 批准→存储调用直接执行→结果返原会话/原 Sender；另一通道不阻塞/不串数据；默认关闭回归与交付文档 |

跨进程/崩溃仅使用自有一次性测试子进程，不发现/操作真实服务。假工具效果写临时计数/日志，绝不做真实高危修改。Fake web 只调用内存 async API，不监听端口；FakeProvider 只证明协议/输入与效果计数，不宣称真实语义/隐私/生产可用。

统一检查命令（方案编写轮次未执行；实施片次的实际结果见各 devnote）：

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/<本片文件>
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
uv run mypy
uv run mypy --strict --exclude '/tests/' src/tau_personal
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
# 完整 diff 审阅后，每片各自本地提交；方案编写轮次未提交
```

## 10. 用户已确认的决策

D1–D12 均已确认，D7 默认行为按用户明确选择更新如下。批准架构/离线开发不等于真实配置或运行授权：

| 编号 | 决策 | 建议 |
| --- | --- | --- |
| D1 | 策略覆盖范围/默认模式 | false 无拦截、空规则、现有工具不默认 ask；只支持显式登记的可恢复工具，精确 allow/ask/deny，未知高危工具不能悄悄暴露；不首批包装 bash/write/edit/MCP |
| D2 | 服务身份 | 新增显式 runtime.owner；可继承已显式 memory.owner，但不从 Bot ID 推导记忆 owner；多通道/审批启用前必须确认 scope 绑定 |
| D3 | 标识与历史 | `telegram:primary` / `web:local` 实例；默认各 conversation 原生历史隔离，仅共享同范围记忆；不默认跨通道 resume |
| D4 | 谁可批准 | 原审批私有路由中的同 owner + approval_answer 能力；跨通道批准仅显式 ACL，不能只看“同 owner”字符串 |
| D5 | hash/短码/参数展示 | hash 完整冻结 envelope，随机 10 位码（非安全令牌）；只显示登记的安全效果摘要，raw 参数 64 KiB 上限，不走 Waku 通用截断预览 |
| D6 | 等待/提醒与容量 | 72h 过期、48h 一次提醒；每会话 1 个、全 scope 128 个未决；效果领取时也校验截止；控制操作有独立有界容量 |
| D7 | Resume 是否再调模型 | **默认不自动调用模型解释**。批准执行本身零模型；持久 event + 原生 CustomEntry 后固定本地通知。需要解释由用户后续主动提问，或未来显式可选开关（计费、无工具）另行启用 |
| D8 | “排空”与停机 | 默认保留当前 cancel+drain（grace=0），不跑完所有 pending；正数 grace 可选，不能承诺取消回滚/无费用 |
| D9 | 关开关时还有审批 | 建议拒绝带未决/unknown 以完全关闭配置启动，先明确取消/核对；不把存量 ask 降成 allow。无历史审批的默认关闭旧库保持原行为 |
| D10 | 平台文件/锁与 WAL | 首版保留 telegram.sqlite3/telegram.lock 与原 FULL/journal 策略，只换中立 owner；平台 WAL 后续单独评审，memory WAL 不变 |
| D11 | 规则管理入口 | 初片仅可信本地 SDK/显式配置管理 rules，无模型修改、无“永久批准”聊天捷径；需要 owner `/approvals ...` UI 再另加小片 |
| D12 | 一次批准的效果保障 | 接受“领取后未知不自动重跑”，只有工具自身幂等/外部查证可加强；不承诺通用 exactly-once；未知处置 UI 不在首批隐式补做 |

执行顺序已确认：P0→P1→P2→P3→P4→P5→P6→P7，每片独立验证/devnote/本地提交并汇报；不得跨到真实部署或隐式推送。
