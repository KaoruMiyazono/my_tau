# 042 — P2：平台 V2 迁移与存储路由边界（离线）

## 结论、授权与限制

基线 `abdd3f9`。用户授权开始 P2，并在过程中确认继续；沿用 [039](039-approvals-and-multichannel-proposal-pending-review.md) 的 D1–D12 和逐片测试/严格检查/完整 diff 审阅/devnote/独立本地提交流程。

**P2 完成 V2 平台 schema、已知 V1 原位事务迁移、scope/实例/路由/游标/receipt 元数据与存储级 SDK API。** 默认 Telegram 入口继续兼容且被限定在原路由；多通道 Source/Sender、路由感知 Worker/Timers 和统一 Service 仍待 P3。没有真实 Web listener、产品审批规则/开关、r 待办或实际部署。D7 默认不自动调用模型解释不变。

所有变更位于 `src/tau_personal/`。没有改上游 Tau、根 tests、pyproject、外部采集器或真实配置；没有读取真实凭证/平台 DB/原生历史/健康数据，没有真实模型/Telegram 请求或服务操作，没有推送。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 不读、不改、不暂存。真实进程测试只创建并清理自己的 SQLite 一次性子进程，不发现/控制真实 Bot/采集器。

**未来获独立授权启动新版时会升级平台库，即使 alwayson_enabled=false。** 本轮只升级临时合成库。仍为 `telegram.sqlite3`/`telegram.lock`、FULL、单连接 owner，不切换已有 journal_mode；memory.db 的 schema/WAL、原生 JSONL 和配置文件均不迁移。升级不保证旧二进制可安全写 V2；不提供自动降级、重新生成或副作用重放。操作者实际升级前需持原进程锁、确认单 owner 并另作完整备份/回退安排，不可在线混跑旧服务。

## 模块与数据契约

- `alwayson/schema.py`：独立 V1 定义白名单、V2 DDL、显式列名单、索引/两个请求状态镜像触发器。
- `alwayson/migrations.py`：版本/绑定核验、DDL/数据复制/序列恢复/回填/完整性检查与回滚；不含 Provider、Native、transport 或隐式重试。
- `alwayson/routing.py`：存储级实例/会话/route/cursor/receipt/分通道投递方法；不是鉴权服务器。
- `models.py / events.py / store.py`：保留旧 DTO 参数前缀/构造与兼容入口，新增 route 元数据和严格默认路由边界；事件/定时解码改用明确列，不依赖 SELECT * 顺序。
- `runtime/session_listing.py` 与 Telegram 调用方：在分页/预览/编号分配前过滤已登记的其它 conversation 历史；不打开 CodingSession 或扫描 transcript。
- `runtime/waiting.py / timers.py`：旧视图/取消/生产者限定默认路由；不会因新增 Web 数据而误消费或误发。

V2 新增八张元数据表，合计十五张业务表（不计 SQLite 内部序列表）：

| 表 | 契约 |
| --- | --- |
| service_scope | 单库单 scope，不透明稳定 id、owner（可空的旧兼容身份）、canonical workspace、旧 binding hash、explicit/version |
| channel_bindings | `telegram:primary` 或受限 `telegram:名称` / `web:名称`；类型/可信配置身份 hash，与 scope 外键关联；不存 transport 凭证 |
| conversations / reply_routes | 实例/peer 与不可变返回目标；复用同 peer 时目标/身份改变报错，不把旧通知改投最近用户/其它通道 |
| native_routes | `(conversation_id,mode)` 当前 Native ID 指针和版本 |
| native_sessions | **持久 native_id→conversation 归属**，轮换后仍保留；只是所有权元数据，不是第二份对话/Agent journal |
| source_cursors | 每实例 opaque 值/version，SDK 更新 CAS；默认 TG offset 和旧 meta 双写，仍单调且保留 update_id+1 语义 |
| ingress_receipts | `(instance_id,external_id)` 唯一；hash/version/operation/status/关联 event/可选 legacy message_id，不存第二份正文 |

重建 events/runs/timers/outbox，旧列、旧 ID/原发送分段/时间/状态均保留并在末尾扩充上下文。events/runs 的 source CHECK 预留 telegram/timer/web/approval；**对外存储准入仍拒绝 approval**，该来源留给后续 core 专用内部事件。event 唯一键为 `(source,origin_instance,external_id)`，outbox 为 `(channel_instance,group_key,part)`；复合外键绑定实例/conversation/route，不允许路由拼接跨界。

outbox 目前仅 text format，不预造真实 Web 卡片/HTTP 响应格式。Encoder 仍显式受信注册，缺失不能回退 Telegram。Delivery/Route 包含平台 scope id，另一库即使 default 名称/行号相同也不能误确认投递。

## 事务迁移与兼容策略

1. 连接保持 FULL，开启 foreign_keys；先 BEGIN IMMEDIATE，识别空库、合法旧四表/七表、显式 schema=1 或 schema=2。其它版本/半套表/未知约束/索引/旧附加触发器/视图拒绝，不盲建缺表或丢掉未知逻辑。
2. 核对原 meta.binding 字节与调用方 Bot/owner/chat/cwd，不把 owner 变化或新 scope 自动当成合法重绑定。SQL 定义仅规范化关键字大小写/语法空白，**不消除引号内值的差异**。
3. 保存旧 AUTOINCREMENT 序列；重命名待重建表，逐条 execute DDL，不用 executescript 导致隐式 COMMIT。基础 requests/session_numbers 原表保留。
4. 建默认 `telegram:primary` / `legacy:main` / `legacy:reply` 及 scope/路由元数据；逐表显式列 INSERT SELECT、计数与旧列 EXCEPT 核对，再删除临时旧表并恢复序列（包括已删除的最高编号）。
5. 回填 current/patrol/alias/offset 与 receipts，创建索引/镜像触发器，检查 FK、默认路由绑定、cursor/native 指针、Native 历史归属与请求镜像；**最后**写 `meta.platform_schema=2` 并 COMMIT。任一错误回滚全部表/数据/序列/版本。
6. V2 重开再核验 schema/绑定/元数据，不自动“修好”异常指针、重分段、修改终态、recover 或重放。业务恢复仍由现有应用/Worker 在其生命周期边界调用。

新 Scope 不从 Bot ID 推导逻辑 owner/memory.owner。旧配置没有 owner 时创建 `owner=NULL,explicit=0` 的兼容 scope，只能走原默认路由。SDK 显式给 `ServiceScope(owner,workspace)` 才能注册新实例；已经是 V2 隐式 scope 时还须明确 `adopt_legacy_scope=True`，保持原 binding/workspace 才可一次性确认 owner，并递增 scope version，使旧 Route 快照失效。显式 owner 后不可借 adopt 改成另一 owner。这个本地 SDK 契约不是 Web 请求体认证，也不是 OS 沙箱。

### 入口去重

默认 TG 仍使用 message_id，原 `kind + NUL + text` digest 为 version 1；update_id 只作 cursor。新实例 version 2 digest 同时绑定 conversation/route/operation/正文，不同实例相同 external_id 可独立处理，同源重复/冲突不再产生事件。SDK default TG 数字入口委托旧准入，不能另起一个执行编号。

requests 的 INSERT/状态 UPDATE 与 receipts 镜像通过同事务触发器衔接，所以本地命令、普通事件和重启状态不会分别占一套可重复执行的 ledger。旧 terminal event 正文已清空且无 request digest 的，回填 digest=NULL/version=0 去重墓碑，不读取 Native 历史猜正文；重放只返回 duplicate，不自动补执行。自定义旧 SDK external_id 不误当 Telegram 数字 message_id，保留原 event 唯一键去重。

新路由准入同样保持输入上限、pending 容量和 outbox 积压边界；rejected receipt 持久保留，不因后来空闲就自动重试。SQLite 准入去重不是工具或跨 SQLite/Native/远端的 exactly-once。

### Native 历史与 run 绑定

仅保存当前指针不足：外通道会话轮换后若丢掉归属，可经旧数字 alias/resume 进入。故增加 native_sessions，回填已知旧 alias/current/patrol，并在新 Native 路由登记后永久保留归属；旧 `/session` 在分页前隐藏已登记的外通道记录，`native_session(number)` 拒绝它们，不能只隐藏标题却仍允许 resume。

不打开原生文件来猜尚未登记的旧历史来源；原有默认数据根中未知归属的 metadata 保持兼容。后续 P3 必须先登记新通道 Native ownership，再对外暴露该会话。

**旧 run 的 native_session_id 一律 NULL，不拿当前指针回填过去。** 新 run 也先持久登记为 NULL，待真实 public prepare/adopt 后由可信调用方 `bind_run_session(run_id,native_id)` 一次绑定；不能后改成新的“最近会话”。存储级方法与测试已提供，产品 Worker 的全面路由/实际绑定接线属 P3，不把 P2 元数据列存在误写成 Native 来源链已经闭环。

## 未装配新通道时的保守边界

旧 claim_next_event、due_timers、take、waiting/cancel 只消费原 conversation/route；即便同一个 telegram:primary 下新增其它 peer，也不被旧 Bot sender 投向默认 chat。source='web' 的存储 run 可由显式 SDK 领取/完成并返回其保存路由，但没有真实接收器/发送器/Native 对话执行。缺 encoder、改目标、混 conversation 批次、跨 scope Route/Delivery 均拒绝。

旧 recovery 只按默认路由处理 Agent 事件；sending→uncertain 的投递恢复和整组阻断按实例隔离，不把其它通道同 group_key 的进度作废。外通道已 claimed/running 存量不会因旧 Worker 重启被自动执行；完整路由感知恢复/调度是 P3 的任务。外通道 timer 只存来源，旧 producer 明确拒绝误路由，P3 再接正确生产者。

## 51 项新增离线验收

- 独立 `tests/fixtures/platform_v1.sql` 与 `platform_v1_fixture.py` 构造旧四表/七表库，不以新版 DDL 冒充旧库；有/无 schema=1、全部原列/状态/序列/指针/保留 pending_call/hash、无 Native/模型回放。
- 十个迁移 fault checkpoint：核验、重命名、建表、四表复制、回填、验证、版本写入，全部整库逻辑快照回滚且随后可升级。
- 错 binding、新版本、半套/外来表、变更 CHECK、旧自定义 trigger；V2 缺索引/镜像、cursor/native/receipt/目标漂移，失败时不改库。
- 显式 owner/workspace、canonical symlink、adopt 许可、scope version；跨实例 external_id、旧/新默认入口、清正文墓碑、自定义旧 external_id、回压/原子准入。
- 发送组/unknown/progress 按实例隔离，缺 encoder 不回退，复合 FK、混批拒绝、返回原路由/一次 Native 绑定、轮换后外通道历史仍隐藏、scope id 防跨库 Delivery 确认。
- **真实一次性子进程**：两个 spawn 进程竞争初始化/同源准入只写一个 event/receipt；复制 runs 后 os._exit(73) 的真实进程中断，SQLite 恢复后全部旧 schema/数据/序列不变，再次升级成功。只对自有测试子进程做超时清理，非真实服务操作。

P1 的 V1 schema 指纹测试随本片**有意升级**改为 V2 版本/旧策略/重开稳定性断言，P1 原指纹留在 041；不是放宽字段保护以绕过失败。新测试还覆盖正式 metadata-only SessionManager 列表过滤，不请求模型或读 transcript。

## 最终检查与审阅

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_platform_migration_p2.py \
  src/tau_personal/tests/test_platform_routes_p2.py \
  src/tau_personal/tests/test_platform_process_p2.py \
  src/tau_personal/tests/test_platform_edges_p2.py
# 51 passed in 1.35s
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 815 passed in 20.93s
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3062 passed, 2 skipped in 162.55s
uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 62 personal source files
# 另对新增六份 Python helper/test 和调整的 P1 测试做 strict mypy：7 files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
# 131 files formatted
git diff --check
git diff --cached --check
```

UTC 最终日志 `/tmp/my-tau-alwayson-p2-final-utc.log`。两项 skip 仍是原 Windows/PowerShell updater；网络禁止 fixture 保持。逐文件检查迁移/白名单/Scope/路由/旧接口/测试，重点复查 schema 最后提交、序列/回执、默认过滤、历史归属与 Native ID 不猜测；随后审阅完整 staged diff 和文档。全部测试仅证明本地协议/状态/故障边界，不证明真实模型语义、医学/隐私合规、分布式 exactly-once 或生产上线可靠性。

下一片 **P3：async Source/Sender/统一 Service 与 Telegram 兼容装配**；再依次 P4–P7。未决审批关闭策略、真实开关、批量对话外发、服务启停、付费调用和推送均未借本片提前执行。个人包仍为源码使用，不自动进入上游 wheel/scripts。
