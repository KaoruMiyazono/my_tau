# 047 — P7：同一服务的多通道、记忆与审批 Mock 验收

## 1. 结论与边界

基线 `7734a2b`。用户要求“开始P7”；本片按已批准 039 的最后验收阶段，先复核指令/真实 API，再用临时状态、实际 CodingSession 与 Mock async adapters 验证完整组合，独立检查/devnote/本地提交，不推送。

**P7 离线 SDK 验收完成，20 项新增测试全部通过；没有实现修复或业务行为变更。** P0–P7 交付的是已验证的显式 SDK 框架/边界，不是生产系统或真实模型语义验收。

仍未提供产品 `runtime.owner`/多通道登记 TOML、可信真实业务工具 registry、真实 Web HTTP/WS/认证/监听端口、跨通道答案 ACL、unknown 外部核对/处置 UI、自动结果解释选项。产品 `runtime.approvals_enabled=true` 继续固定报未就绪：缺少真实审计 registry 的产品 profile，不能为宣称“验收完成”而删掉安全 guard。默认关闭不加载审批工具、不隐式把 bash/write/edit/MCP 变成可恢复 effect。进一步产品化需另列交付/审核，不暗中包含在此测试片。

未打开/改写真实配置、凭证、Native 历史、平台 DB、记忆或健康数据；没有真实模型/Telegram 请求、服务/采集器启停、真实端口、部署或 push。仅临时目录内的锁、SQLite/Native/记忆、合成文件效果与内存 Source/Sender；本片新测试不创建子进程；全量回归沿用先前自有进程测试，不扫描历史 PID。无关 `dev-notes/bot-telegram-data-path.md` 未读/改/暂存。Tau core、根 tests/pyproject/上游文档、外部采集器均不改。

## 2. 为什么不是再写一套假 Agent

`tests/multichannel_p7_fixture.py` 是 typed disposable assembly，不是产品入口：

1. 在临时 data_dir 持有原公开 process_lock，实际 Service.start 先 prepare 所有 Source，再由 bootstrap 创建**唯一** PlatformStore/连接。
2. 显式 ServiceScope("synthetic-owner", canonical workspace)；memory root 与相同 owner/workspace 显式构建，和 Bot/通道 ID 无关。
3. 只创建一个 MemoryRuntime，借给全部主/巡检 Host；同一 ApprovalFlow/规则仓库、一个 routed Worker、一个 routed TimerLoop、一个 Dispatcher。
4. 注册两个以上真正被消费的 AsyncSource/Ingress/Sender Protocol 实例；Source.run 从内存 queue 接收，BoundIngress 做持久准入，Sender 真实消费 outbox 并返回结构化结果。没有 socket/listener，不替换成“直接调用工具就算渠道”。
5. 实际 public CodingSessionHost.open / native prompt / prepare/adopt / ExtensionRuntime 执行。CountedProvider 包装 FakeProvider，记录公开 session_id 与流活跃峰值；不接管 Native 历史，不直接写 JSONL 或仿造 ToolResult。
6. 托管 raw executor 有固定临时文件目标，保存冻结 call ID/args/effect_key，直接效果时断言正由唯一 Worker.active task 执行、没有并发模型流。它不是通用 write/shell 工具。
7. 使用同一个假 UTC Clock，推进时只 wake **实际 TimerLoop task**，不是手工绕过调度器伪造 timer/approval event。

首个正向闭环按可重复次序喂入：

- Web main 原生调用 schedule_task，平台保存原 Web route/mode；公开 follow-up 完成普通回合。
- Clock 前进 5 分钟，TimerLoop 创建 Web patrol 事件；真实巡检 Host 的 managed_action ask，后续同批 sibling 不执行，public cancel/drain 后 ready。
- Telegram 用相同 external_id 提交自己的普通问题，照常完成自己的 Native 回合；Web 新输入留在槽后。
- 同 logical owner 的 Telegram 不能批准 Web；Web 原私有 route + approval_answer 才能批准。短码本身不授权。
- 原冻结 call ID/args 直接执行一次，真实合成文件只有一行；默认不请求结果解释模型。
- 原 Web **patrol native_id** 收到唯一 approval_result CustomEntry；结果子 run/event 关联原父/route/mode，terminal 只到原 Web Sender。随后才运行槽后排队的 Web main 输入。

总计 Provider 调用数与预期一致，peak=1；直接 effect/回灌不追加 Provider 请求，原始敏感合成结果经 descriptor 固定映射后不进入 Native history/通道。效果与单次 API 计数是协议证据，不是 scripted 文本的语义证明。

## 3. 六份新文件、20 项证据

### A. `test_multichannel_e2e_p7.py`（4）

- 完整 Web 定时→patrol ask→Telegram 继续→原路由批准→一次真实合成文件效果→原巡检 CustomEntry/原 Sender→放行排队输入。
- Telegram/Web 相同 external_id 各一个回合，同源重复不调用、改正文 conflict；Native transcripts 不串、legacy alias 不暴露 Web 会话。
- Web owner deny / r cancel 均无 effect/解释模型，原会话持久确认后才释放槽。

### B. `test_multichannel_memory_p7.py`（3）

- Web 原生 memory_save 的同一事实，Telegram 原生 memory_manage.search 在未授权时空；**另一次可信本地主人 set_recall** 后才可返回。不是批准工具就获得记忆外发许可，也不是靠 bot ID 共享。
- 同一 Runtime、canonical workspace symlink 得到同 memory scope；memory WAL 与平台物理路径不同。只在 runtime.call 的自有线程内对**个人 MemoryService** 的已有内部事务做只读 PRAGMA 观测，没新增连接、更没读 Native 私有字段。
- 四个已完成请求位于同一原生主会话，随后 ask/批准/outcome 仍无事实/规则候选/巩固 job 自动生成；auto_recall/consolidation 配置和两个 Fake auxiliary 都存在，但 Always-On/generated/approval 没有可信人类原文能力，gate/aux 调用为零、Host 无 consolidation owner。
- memory=False 时，多通道审批仍完整运行，不创建 memory.db，也不注册 memory tools。

### C. `test_multichannel_recovery_p7.py`（3）

- Web 已批准未 started：整服务关闭重开，先注册原通道 codec 再恢复，精确恢复原 Native ID，原样执行一次；重新投递相同答案去重，非原 Sender 没有审批通知。
- Web effect 已有一行文件效果后取消：真实异步 cleanup 被 gate 阻塞时，DB 仍开、Memory 尚未关、晚到 ingress 已关闭、其它通道 pending 不提前运行。释放 cleanup 后才完成关闭；重开只记录 unknown、不重复 raw，unknown 槽保留，Telegram 确知未开始的持久输入可继续；完全 disabled startup 仍拒绝 unknown。
- Web terminal 投递 uncertain：重开不再执行 effect、不重建 Agent/Native 记录或请求模型，也不重发 uncertain；同源重复答案无新效果。

P6 的六个自有真实进程崩溃测试仍在完整回归中，本片不另造进程或重复实现恢复协议。

### D. `test_multichannel_lifecycle_p7.py`（5）

- 五个 conversation 触发最多四个缓存的 settled-only LRU 淘汰；第六回合恢复最初精确 Native ID/自己历史，不重放旧模型/工具，借用同 MemoryRuntime 不随 Host 淘汰关闭；saved managed wrapper 不能变成免批入口。
- Source prepare 失败、审批装配缺失、长期 Source task 失败均共同安全关闭/无自动重启，固定诊断不泄露合成异常正文，锁可重新取得。
- 活动时同锁不能第二次获得；重复 close 安全，关闭后的 Ingress.accept/advance 不碰已关闭 DB，全部 pollers/timer/sender/control tasks 已 settle，Memory 已关，最后释放锁。

### E. `test_multichannel_boundaries_p7.py`（5）

- Telegram Native list_waiting 不看见 Web r/码/参数；Web owner view 只在原 route 本地呈现安全码/摘要，prompt 正文“批准 CODE”不是 Source 的 owner answer 操作，仍被槽阻挡。
- 已注册的 Web 同私有 owner 但缺 approval_answer 不能批准，不能凭通道注册得到权限。
- 非 private Source 即使 capabilities 包含命令也不能 prompt/answer/view，另一授权通道照常可用。
- 外部 operation=approval_result、external insert_event(source='approval')、伪造 DTO owner 均拒绝，不能伪造结果/模型来源。
- 集成 SDK 通过后，临时 TOML approvals_enabled=true 仍固定 not-ready。未悄悄把缺少真实审计 registry/产品装配的 CLI 变成可启用版本。

## 4. 交付使用方式与责任分界

不需要真实 token、账号、配置、采集数据或网络。运行本片：

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_multichannel_e2e_p7.py \
  src/tau_personal/tests/test_multichannel_memory_p7.py \
  src/tau_personal/tests/test_multichannel_recovery_p7.py \
  src/tau_personal/tests/test_multichannel_lifecycle_p7.py \
  src/tau_personal/tests/test_multichannel_boundaries_p7.py
# 20 passed in 1.12s
```

要研究 SDK 装配，读 helper 的 bootstrap/factory 与首个 E2E，不复制私有运行目录。SDK 调用方负责显式锁/Scope、受信且已认证 Source/Sender、已审计 descriptor/implementation revision/纯校验/预览/结果过滤/权限/CAS/timeout/外部幂等或核对契约、同一连接 owner 与完整生命周期；注册名/schema/短码都不能替代这些证明。Fake 身份不代表已实现 Web 网络认证；SDK 的宿主 Python 权限也不是 OS 隔离。

P5/P6 的核心继续负责：原子 park/lease 撤销、ready 屏障、决定 CAS/期限、高水位、started 记录、无模型 frozen effect、持久 outcome/Native 回执、unknown 不重跑和未确认槽保留。Memory 只按显式 scope/版本权限共享，不自动把审批变成人类原文/永久规则/外发授权。

默认无自动结果解释；CustomEntry 持久化并不表示模型已经读到正文，也没有额外的“后来提问自动注入结果”桥。仍不声称在途取消回滚、没有费用、零延迟、通用 exactly-once、完整 DLP、加密/安全擦除，或真实模型/医学/隐私/生产验收。

## 5. 完整检查

```bash
PYTHONPATH=src uv run mypy
# 125 native source files
PYTHONPATH=src uv run mypy --strict --exclude '/tests/' src/tau_personal
# 78 personal source files（无新增实现）
# 本片 6 份新增 helper/test strict mypy 通过
PYTHONPATH=src uv run ruff check src/tau_personal
PYTHONPATH=src uv run ruff format --check src/tau_personal
# 179 files
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 1101 passed in 33.49s
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3348 passed, 2 skipped in 186.71s
```

两项 skip 仍是 Windows/PowerShell updater。本轮完整 UTC 首次通过，无 Tau core/根 tests 改动。完整 staged/unstaged diff 逐项审阅与两侧 --check；最终 index 与已审阅差异比对。证据 `/tmp/my-tau-approvals-p7-final-utc.log`、`/tmp/my-tau-approvals-p7-reviewed.diff`。

个人包依旧 source-only、不自动加入原 wheel/scripts。平台仍 telegram.sqlite3/telegram.lock、V3/FULL/current journal；memory schema4/WAL 独立。没有启用任何真实开关/默认任务、服务或启动项，未推送；未来真实配置/模型外发/费用/运行/部署/推送必须分别授权并重新发现实际进程/锁状态。
