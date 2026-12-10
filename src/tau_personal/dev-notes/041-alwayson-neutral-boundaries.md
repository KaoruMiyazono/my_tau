# 041 — P1：Always-On 中立状态边界与兼容入口

## 范围与结论

基线 `a42f049`。用户授权开始 P1，依照已批准 [039](039-approvals-and-multichannel-proposal-pending-review.md) 的顺序和 D1–D12 决策执行：规划→最小抽离→离线测试/严格检查→完整 diff 审查→本文→独立本地提交。

**P1 完成通道无关状态 owner、DTO、纯校验与实际被消费的小型 Protocol 抽离；旧 Telegram 入口继续兼容。** 没有改变 schema、来源枚举、记录格式、默认开关、配置字段、任务/发送恢复语义或资源授权。P0 仍只是测试原型，不因本次移动就成为产品审批。

仅修改 `src/tau_personal/`，没有修改 Tau 核心、根 tests、pyproject、外部采集器、真实配置/凭证/原生历史/健康数据。没有真实模型/Telegram 请求、服务操作、付费探针或推送。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 未读、未改、未暂存。所有运行状态/Native 会话都来自临时合成 fixture，网络禁止 fixture 继续生效。

## 模块与最小变更

```text
alwayson/
  __init__.py       # 不做新 Service/Provider/Agent 的自动装配
  models.py         # 同一 EventRow/TimerRow/Delivery，V1 Source/Mode/Repeat/LegacyBinding
  validation.py     # 原 utc_stamp/parse_zone，无 ambient discovery
  ports.py          # DeliveryEncoder、TimerStore、WaitingStore
  events.py         # 原 AlwaysOnStore mixin/SQL/方法，借用唯一连接
  store.py          # PlatformStore：原单连接/事务/inbox/outbox/session alias owner
channels/telegram/
  alwayson_store.py # 旧公开类/类型/utc_stamp 的原对象 re-export
  store.py          # ChannelStore(PlatformStore)：同一实例，注入 chunks/原安全诊断
runtime/
  worker.py / alwayson_environment.py # 类型依赖 PlatformStore，不再依赖 ChannelStore
  timers.py / waiting.py             # 只依赖各自实际需要的小型 Protocol
  scheduling.py / turn_prompts.py    # 从中立 models/validation 取 DTO
  timezones.py                      # parse_zone 兼容 re-export，zone_of 原样保留
```

不能只移动 AlwaysOnStore：原 ChannelStore 直接 import Telegram chunks，还在构造/准入错误中生成 Telegram 前端诊断。故一并抽出 PlatformStore；新中立构造必须**显式注入** DeliveryEncoder，没有 Telegram 默认回退。ChannelStore 只是继承，不创建委托 store，不增加连接；旧构造 `ChannelStore(path,binding=...)`、`.db`、public 方法仍可用。

原 SafeFailure 的 BINDING/STORAGE 呈现留在 Telegram adapter，通过两个小型错误工厂保留原诊断；core 绑定不符为固定 BindingMismatch，不引入 HTTP/Native/UI 或 raw 异常正文依赖。事件准入插入失败仍整体回滚，不能只保留新的 core RuntimeError 而悄悄丢掉旧诊断。

DeliveryEncoder 是受信、纯同步分段函数的 Protocol，**不是沙箱或任意 callback 的 I/O 防护**。保留原调用时点：queue 在构造语句时分段，finish_run 在原事务中分段；SQL 状态/投递写入仍按原事务。没有把“所有编码都在事务内”写成新承诺，也不为分段新增网络等待。

TimerStore 只列生产者使用的六项方法，可用不含 SQLite 的小对象实现；WaitingStore 暴露现有元数据查询连接与取消/定时查询方法，不引入正文读取。Source/Sender async port 和统一 Service 尚不在 P1 预造，留待 P3 结合 P2 路由 DTO 实现。

## 不迁移、不换库的兼容证据

改动前，以 **a42f049 原 ChannelStore** 在一次性临时库捕获完整 `sqlite_master(type,name,tbl_name,sql)`（稳定排序、规范 JSON）的 SHA-256：

```text
7f3942f10863aeb5dc2ffe5eddce8ae0000bab234f073f0e96f912f9dd6d92b1
```

改动后中立 store 与旧 adapter 新建库都与该指纹完全相同，包括表/约束/索引/SQLite 序列表定义。不是拿改动后的两种构造相互比较后就声称没有 schema 漂移。

- 仍为原七表，未增加 platform_schema、route/owner/审批表或 source='web'/'approval'，user_version 仍 0。
- FULL/synchronous=2；新临时库仍 DELETE journal，没有擅开平台 WAL。合成测试另验证：若已有库先前显式选 WAL，重开也不将其改回 DELETE。
- 旧 outbox part/text/status/attempts/not_before、offset、current/patrol 指针、session alias 和 sqlite_sequence 在 adapter→core→adapter 重开后完整相同；构造不顺便 recover/replay。
- Telegram 原 chunks 未改：UTF-16 3500、最多 10 段、空文本 fallback、孤立 surrogate 替换、截断通知均逐段保持一致。
- pending/sending/sent/failed/uncertain/obsolete/cancelled 的存量行不因抽离复活；已有全量恢复测试继续验证 sending→uncertain、未知不重发/不重跑。
- 路径/进程锁仍由旧装配使用 `telegram.sqlite3`/`telegram.lock`，本片没有改名/搬迁。Memory 数据库/范围/WAL/辅助外发权限完全不变。

此外用 HEAD 原源码与新源码作逐方法 AST/值比较：AlwaysOnStore **全部方法**、schema SQL、三个 DTO、utc_stamp、parse_zone、zone_of 一致；原 store 的 19 个方法 AST 一致，只有构造/编码注入/错误工厂调用三处适配变化，另外新增两个错误工厂。runtime consumer 只改导入/类型注解，没有改 Worker/Timers/Waiting 的执行逻辑。

## 新增 `tests/test_alwayson_neutral_p1.py`：19 项

| 验证 | 项数/证据 |
| --- | --- |
| 公开兼容导出/继承关系 | 1：类、类型别名、UTC/时区函数对象相同；ChannelStore 继承唯一 PlatformStore，不是第二套实现 |
| 改动前 schema 指纹/SQLite 策略 | 2：core/旧 façade 均等于旧库指纹，FULL/DELETE/user_version 不变，无自动 run |
| Telegram 编码 | 6：空/短文本、边界 emoji、多段截断、孤立 surrogate、长混合文本逐段一致 |
| 非 Telegram 编码注入 | 1：显式 custom codec，顺序发送与 uncertain 处理仍走同一 owner，无 Telegram fallback |
| 单连接与失败清理 | 1：直接计数 sqlite3.connect，构造只一次；绑定失败也关闭连接、旧诊断不回显绑定 |
| core/adapter 错误边界 | 1：core 固定 BindingMismatch，旧 adapter 仍 SafeFailure/STORAGE，准入失败 ledger 回滚 |
| 非空库双向重开 | 1：所有七表/序列/指针/文本/发送状态完整相同，没有重分段/恢复/工具回放 |
| 已有 journal 模式 | 1：只在合成库显式选 WAL，adapter 重开不擅自重配 |
| 编码异常事务回滚 | 1：finish_run 状态、payload、进度作废/投递一起回滚 |
| 依赖边界 | 1：core 文件无 channel/runtime/Provider/Native/UI/HTTP 导入；共享六个 runtime consumer 无 channel 导入。AST 检查不是 OS 隔离/形式证明 |
| 最小 TimerStore | 1：无 DB/Host/transport 对象也能生产一次 timer 事件 |
| Waiting 元数据边界 | 1：SQLite authorizer 拒绝读 outbox.text，视图仍能正常工作 |
| 真实 Worker + Timer + core owner | 1：自定义编码器/临时平台库、真实 Native 双会话与 FakeProvider；主回复正常、巡检 SILENT 不投递、无第二 Agent/runtime |

已有 Telegram 授权/命令/ACK/progress、去重/回压、429、未知恢复、关闭/drain、健康和 M1–M5、P0 全部进入复验。FakeProvider 只验证通路与调用/状态，不证明真实模型语义、生产可靠性、医学/隐私合规。

## 最终验证与审查

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_alwayson_neutral_p1.py
# 19 passed in 0.18s

PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
# 764 passed in 20.15s

TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3011 passed, 2 skipped in 158.44s

uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 59 personal source files
uv run mypy --strict src/tau_personal/tests/test_alwayson_neutral_p1.py \
  src/tau_personal/tests/approvals_probe.py \
  src/tau_personal/tests/approvals_probe_extension.py \
  src/tau_personal/tests/test_approvals_native_p0.py \
  src/tau_personal/tests/test_approvals_native_batch_p0.py
# 5 strictly checked test/probe files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
# 122 files formatted
git diff --check
git diff --cached --check
```

完整 UTC 日志 `/tmp/my-tau-alwayson-p1-final-utc.log`。两项 skip 仍是原 Windows/PowerShell updater。源码搬移审查先核对 AST/SQL/DTO 与旧版本，再逐文件读新实现/Protocol/adapter/测试、runtime 增量与文档，最后审完整 staged diff；不把大段搬移作为无需 review 的理由。

开发时的新测试严格类型检查发现 sqlite3 isolation_level 参数应为字面量联合，已明确标注；格式/导入检查均修正，没有 type-ignore、放宽类型检查或改旧数据库约束。最终源码/断言更新后重新完成个人与 UTC 全量回归。

## 下一片与保留边界

下一片 **P2：版本化 V2 平台 schema 与实例/游标/幂等/路由迁移**。本片中立的是代码依赖与 owner，不是已经支持任意通道：V1 Source 仍 telegram/timer、binding 仍旧四元组、requests 仍整数 ID、offset/current/patrol 仍全局旧语义；必须等 P2/P3 才扩展，不能把自定义分段函数当作 Fake Web Source/Sender 已交付。

审批规则/完整 envelope/hash、owner 回答、持久 Park、直接执行/unknown 处置、r 待办、提醒过期、跨通道会话和统一 Service 仍按 P2–P7 逐片实现。D7 默认不自动解释不变；真实配置/调用/部署/推送仍需另行授权。源码目录仍不自动进入原 wheel/scripts。
