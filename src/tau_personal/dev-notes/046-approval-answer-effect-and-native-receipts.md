# 046 — P6：Answer / 零模型 Effect / Native 结果回执（离线 SDK）

## 结论、授权与仍不开放的内容

基线 `cd5a353`。用户要求“开始做P6”，开发中再确认“继续跑”。按已批准 039 的 P0→P7 分片流程，全部实现/测试/文档位于个人目录，独立本地提交，不推送。

**P6 已完成离线 SDK 闭环**：主人原路由有界控制、决定/入站去重/ACK 的同连接事务、唯一 Worker 无模型执行冻结调用、持久 started/unknown、唯一 outcome event、公开 ExtensionAPI.append_entry 的原会话 CustomEntry、可核验回灌回执、固定状态通知、48h/72h 提醒过期和未 started 的 r 取消。D7 不自动解释，结果回灌不调用 prompt/continue、不伪造旧 ToolResult。

产品 `runtime.approvals_enabled=true` **仍固定报未就绪**，默认 Application/配置不自动创建 Flow 或开放审批 Source。P7 的完整多通道/共享 Memory Mock 验收尚未交付。没有真实业务 ToolDescriptor、真实 Web/监听端口、跨通道答案 ACL、通用 shell/write/edit/MCP 包装、未知业务外部查证/处置 UI、自动模型解释选项或自动清除未知槽。

未读改真实配置、凭证、平台 DB、Native 历史或健康数据；无付费/真实模型/Telegram 请求，无真实服务启停/采集/部署/推送。进程测试仅对自己的临时合成子进程 os._exit/必要时 terminate+join，不使用历史 PID。保留无关 `dev-notes/bot-telegram-data-path.md` 未读/未改/未暂存。Tau core、根 tests/pyproject/上游文档/采集器均未修改。

## 1. 模块与已有 schema

新增：

- `alwayson/approval_outcomes.py`：借用同一 PlatformStore/连接的 started、outcome、内部 event、结果子 run、回执/通知/槽状态与期限事务。
- `runtime/approval_flow.py`：P5 ApprovalRuntime 的显式 P6 子类，核验 Native 证明、短期 execution permit、直接 raw executor、公开 append 与恢复对齐。
- `runtime/approval_controls.py`：与 Agent 独立的有界主人控制队列，只有本地读/决定/ACK，不执行工具或模型。

复用 P4 已预留 approval_executions/requests/slots/runs.phase/parent_run_id、V2 events/receipts/outbox。**仍为平台 V3**，不新建旁路库或修改 journal/FULL、memory schema/WAL。冻结 pending/envelope/hash 不覆写、不清成 allow。

P5 Base Runtime 的 not-ready guard 保留；未显式绑定 Flow 的 inspect 连接仍不能驱动 Service/Worker/Timers/Dispatcher。旧默认关闭/无未决库不加载新业务工具、不读取审批规则去拦截原通用工具。

## 2. Source → 主人独立控制

TelegramSource 新的显式 SDK `approvals=True` 只给已认证的单 owner 私聊准备 approval_answer/view capabilities；默认 False。复用非 bot、私聊/owner、消息类型/时间、Bot suffix 认证，不从正文接受 owner/private/source/route。

只识别 `/approve CODE`、`/deny CODE`、本 Bot suffix 和**整条** `批准 CODE`/`拒绝 CODE`。格式/码错误固定本地拒绝，不交模型猜；裸 yes/no 不批准。默认产品 Source 仍不开放这些新命令。

BoundIngress 只从可信 PreparedSource + 持久 Route + 显式逻辑 owner 构造 ApprovalActor。Flow 中 `/waiting` 走 owner 视图（安全 label/summary/code + 原 t/m 元数据），`/waiting cancel rN` 走独立取消，不当普通 prompt 或 3 秒合批。非默认 Source 同样只能在**自己原私有路由**回答，知道短码/同 owner 字符串不能跨通道批准；没有隐式跨通道 ACL。

控制队列一个任务、至多 8 pending + 1 active；ACK 有独立全 scope 32 pending/sending groups，普通 outbox 32 满不挡必要审批控制。控制满时不记录决定/消耗新消息 ID。Native 证明只读且在事务外，最终版本/hash/policy/route/native/ready/期限 CAS 在事务内再核对。

共享 claim_ingress/requests/ingress_receipts，默认 Telegram message_id 与普通 prompt/cancel/query **同一编号空间**，不用 update_id 当业务 ID。一次短事务完成 receipt claim、决定、必要 outcome event、旧卡/提醒作废、固定 ACK 及终态 receipt；codec/DB 失败整笔回滚。预期拒绝的子组合用 SAVEPOINT 回滚，不吞掉部分业务写入。ACK 仅说明当前决定状态，绝非 effect 完成。

approve/deny 首次决定胜出，重复/相反答案返回既有状态，不再执行。单独的主人 waiting-cancel 可在 approved_queued 尚未 started 时 CAS 撤回；保留原 approve 的决定审计，撤回有自己的共享 ingress receipt，不把它伪装为首次 deny。已 started/unknown 不因取消答案被改成“无效果”，更不释放其槽。

## 3. 唯一 Worker 的直接 effect

同一个 Agent Worker 在普通事件之间处理一个 approval 工作槽，再给其它 conversation 普通事件机会；不是新增 Agent/执行 Worker。active task 纳入现有取消、超时清理及关闭 drain。普通 event claim/recover 显式排除 source=approval，由专门记录协议消费，不渲染成用户 prompt。

Worker 显式恢复原 route/mode/native_id（主/巡检分开），允许复用已确认的缓存 Host，缺失则 public prepare/adopt 精确恢复。不能取最近会话或复用另一个通道 Host。重新核对 FrozenCall、schema/implementation/policy revision、原 route/version/current native pointer、settled anchor 与原始完整 Native ledger hash。描述符仍受 P5 审计 profile/资源诊断限制，不从同名/schema 推断 raw executor。

在调用 raw 前，BEGIN IMMEDIATE 原子领取 approved_queued → executing_approved + 唯一 approval_executions.started/attempt_id/hash/revision。deadline 在 claim 当刻用持久 UTC 高水位核对，now>=expires 即生成 expired、不调用 raw；延迟 sweep 不放宽。

随后在事务外直接调用登记捕获的 ToolExecutor，传冻结 call ID 和 args，**不重新请求模型生成/改写参数**。参数校验不得填动态默认值或改写。短期 ExecutionPermit 绑定本 task/run/name/hash/call，一次消费后撤销，旧 parked RunLease 不复活；复制 Context 到其它 task 不能取得 effect key。`current_effect_key()` 给已审计底层业务可选稳定 run/hash/attempt key，不篡改冻结参数，也不承诺远端 exactly-once。

raw 正常返回须经 descriptor.filter_result：只留文本，不通用携带 details/image/raw exception/progress；文本最多 6000 UTF-8 bytes，完整 canonical outcome ≤8000 bytes。过滤错误/超时/取消/异常或成功未能落库都保守 unknown。只有描述符明确保证“没有效果”的 EffectRefused 才记录确定 refused；宿主/业务权限与 CAS 检查仍须在业务执行器内做。

执行本身零模型**不等于无副作用/免费**；批准的业务可能有成本。同批 ask 前的旧 allow 效果不回滚，取消也不是 rollback/零时延承诺。描述符是可信本地审计契约，不是机器证明代码无害，插件/Python 仍有宿主权限。

## 4. durable outcome 与 Native 回执

已知结果/unknown 在同一平台事务写：parent 固定 outcome_code、execution ended/safe_result/result_hash、唯一 source=approval / external_id=approval:<parent>:outcome 事件、原 conversation/mode/route/parent。body 带 outcome_key、parent/hash/code/安全结果和 domain-separated SHA256，不存原始错误/思考。路由再次比对完整冻结 Route，变化不能改投新目标。

结果事件由 core 内部创建，外部 Source 无法提交平台 source/parent/outcome。原始输入已在 Park 终结，结果不重新打开父 events，不合批，不自动进入 Memory 或获得人类原文/M4 外发许可。

结果子 run 使用同一个原 native_id，阶段为 approval_recording → approval_appending → approval_recorded；append intent 在首次 Native 写前提交，CAS 只有一个写入者。正常路径：

1. public entries 核对原 settled ledger/leaf，exact restore 不得偷偷改分支。
2. awaited **公开 generation-bound ExtensionAPI.append_entry('approval_result', safe_record)**。独立 tracked task + shield/drain，外部取消不能让 Native 写还没 settle 就先关闭 DB/Host。
3. public entries 验证唯一 outcome key/hash/完整 data、parent anchor、active leaf；剔除自己的这一条后必须仍等于原 ledger hash。
4. 同一平台事务记 child/parent approval_recorded、事件 done/清暂存 body、固定状态通知，再释放**已确认且非 unknown**的 slot。

成功/拒绝/取消/过期等通知为固定状态，不贴 raw 结果；unknown 明确保留槽并要求核对。没有 send_custom_message(trigger_turn=False) 冒充持久回执，没有直接写 JSONL，也没有伪造 ToolResult。CustomEntry 本身不代表模型已读正文，P6 不实现后来提问时的自动上下文注入/自动解释；D7 默认费用为零模型。

## 5. 恢复与期限/关闭边界

Service 在启动 Dispatcher/Source admission 前等待 Worker.prepare_approvals：防旧 ready 卡片在恢复证明尚未核验时被发送。保持一个平台 owner/Agent Worker；query-only Worker 可显式借用同 Flow guard，不是另一个 Agent。

- approved_queued 没有 started：仍有效可下一 Worker 槽执行一次，过期则不执行。
- started 没有已提交结果：生成 execution_unknown 结果，不接管、不重跑；即使临时效果文件尚不存在，也不能因“没看见效果”重试。
- outcome 已提交：只处理结果事件，不调用 raw/模型。
- Native append 已开始/未知：只读按稳定 key/hash/原 ledger 对齐；匹配一条可补平台回执，无须创建 Agent Host。无条目、重复/不同内容/错误 parent/分支变化则 approval_recording_unknown，保留槽/固定提示，**不盲目重 append**。
- 已记录 unknown 的槽仍保留，期限不会把它清掉；没有隐式“核对成功”或业务 retry UI。
- sending 恢复 uncertain，不能因投递未知再执行工具、再生成结果或再调模型。

TimerLoop 显式借同 Flow/连接，独立于忙碌 Worker sweep。48h 一次提醒、72h 过期，UTC 高水位防重启/回拨延期；先 expired 再 remind。旧 P5 隔离终态也有界补齐结果事件。提醒/过期都不调 Agent。批准/终态立刻作废 pending 卡/提醒；Sender 对 request **和 remind** 都检查 ready/parked/未过期，即使 sweep 未赶上也不发过时提醒。已经 sending 的请求无法撤回，不承诺回滚消息。

期限在 Native 还没 ready 时到达也不能丢失握手：Native drain 后仍验证并保存 settled proof，记录 expired 结果后才释放槽；不能把迟到 ready 当作延长期限。

停机先关闭 admission/设置 Worker 停新 claim，再撤销/停止/加入 Sources 和控制队列，停止 producer，取消并 drain 已开始的 Worker/query/effect/Native 写，再停 Sender、Memory、平台库；外层 lock/借用 Provider/transport 最后。grace=0 不跑完 pending，未 started 保留；started 清理为已知结果或 unknown。真实 Collector 生命周期不在此片改动。

## 6. 离线证据与限制

51 项新测试（5 test + 2 helper）覆盖真实 Native post-hook FINAL args→Park→主人批准→raw executor→CustomEntry，无额外 Provider 调用；拒绝/取消/过期无 effect；重复/相反/竞争答案与共享编号；owner/private/capability/原 route；声明超时/原始异常/过滤失败/确定无效果拒绝；取消/关闭在途 effect；Context 复制；回灌写前/写后失败及只读恢复；expired before ready；忙 Worker 不挡 ACK/期限；过时提醒屏障；codecs/控制容量/metadata SQL authorizer；变更 ledger/policy/pointer/route/运行中 descriptor revision；含 hash 的完整结果体边界、错码和超大 r 编号本地拒绝；确认后才恢复排队输入。

六个**真实自有进程**在 started committed、outcome 事务内、outcome committed、append intent、Native appended、recorded 事务内 os._exit(76)。效果文件最多一行；恢复不执行 raw/模型；无法确认 Native append 则明确保留槽而不是偷偷补跑。结果/回灌未知和 effect unknown 分开，不把“工具成功但回灌未确认”改成工具失败。

```bash
PYTHONPATH=src uv run pytest -x -q -W error \
  src/tau_personal/tests/test_approval_flow_p6.py \
  src/tau_personal/tests/test_approval_unknown_p6.py \
  src/tau_personal/tests/test_approval_deadlines_p6.py \
  src/tau_personal/tests/test_approval_controls_p6.py \
  src/tau_personal/tests/test_approval_recovery_p6.py
# 51 passed in 5.08s
PYTHONPATH=src uv run pytest -x -q -W error src/tau_personal/tests
# 1081 passed in 31.62s
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 3328 passed, 2 skipped in 180.45s
PYTHONPATH=src uv run mypy
# 125 native source files
PYTHONPATH=src uv run mypy --strict --exclude '/tests/' src/tau_personal
# 78 personal source files
# 7 份新增 test/helper strict mypy 通过
PYTHONPATH=src uv run ruff check src/tau_personal
PYTHONPATH=src uv run ruff format --check src/tau_personal
# 173 files
```

最初一次全量在未改动的 `tests/test_tui_app.py:6778` spinner 第一帧时间断言偶发失败（⠹ vs ⠋）；原测试单独重跑通过，完整 UTC 重跑及最终实现复验通过，未改测试/上游 TUI。两项 skip 仍是 Windows/PowerShell updater。

完整 staged/unstaged diff 与两侧 --check；`/tmp/my-tau-approvals-p6-reviewed.diff`、`/tmp/my-tau-approvals-p6-final-utc.log` 为本地审阅/回归证据。无 push，无真实运行许可。

下一片 P7 才做完整 Mock 多通道 + 共享 Memory acceptance 和交付边界复核。离线 scripted Provider/effect 计数不是模型语义、医学/隐私/生产验收，不证明分布式 exactly-once、OS 隔离、完整 DLP、加密或安全擦除。个人包仍 source-only，不自动进入 wheel/scripts。
