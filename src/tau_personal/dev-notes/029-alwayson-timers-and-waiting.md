# 029 — Always-On V1 Step 2：定时计算、唤醒循环与 waiting

## 计划与范围

从 Step 1 的 `0a43a56` 继续，按设计仅完成 Step 2：

1. 实现 IANA/固定偏移时区与重复发生点计算，明确 DST 边界；
2. 实现防补发风暴、先事件后推进的幂等写入、可注入时钟/等待的 TimerLoop；
3. 实现 t/m 待办的元数据查询、当地时间显示、乐观锁取消；
4. 临时数据库、假时钟和事件屏障测试，再全量回归、完整 diff 检查、文档和独立本地提交。

没有改上游、根 tests、打包配置、真实配置或外部采集器。没有接入 Telegram 命令、应用启动/关闭、Worker、Host 或 Extensions；没有启动真实服务或请求真实模型。

## 实现位置与职责

- `runtime/timezones.py`：共用 `parse_zone`，以及惰性的 `zone_of` 时区发现；Step 1 的私有时区验证移到这里复用，未改表结构。
- `runtime/timers.py`：纯发生点计算、`fire_timer`、`TimerLoop`、可清理的双事件等待。
- `runtime/waiting.py`：`WaitingItem`、`list_waiting`、`cancel_waiting`、`format_waiting_text`。
- 三个新增测试文件均位于本目录 tests。

这些模块没有第二个 Agent 或数据库连接。TimerLoop 只向原 ChannelStore 写事件，CodingSession 仍是唯一历史 owner。SQLite 操作、取消回调和循环应保持同一 asyncio 线程，不可把共享连接送进 `to_thread`，也不支持另一个进程绕过现有应用锁。

## 时间规则

### 时区与 UTC

显式时区 → `TZ` → `/etc/localtime` 软链中的 IANA 名称 → 固定 `+08:00`。显式非法值拒绝；不可用的环境/软链提示继续回退。不解析任意 POSIX TZ 表达式或读取任意 TZ 指定文件，也不会由固定偏移猜测 IANA 名称。

发现过程在调用时才发生；可传入假 environ/localtime，测试不读取真实 `/etc/localtime`，IANA 测试使用已安装的公开时区数据库。所有数据库时间仍为严格微秒 UTC ISO；计算入口拒绝 naive datetime，存储前由 `iso_utc()` 归一化。

### Calendar 与 interval

每日/工作日逐个本地日期重新组合 HH:MM 并转 UTC，禁止对 UTC due 直接加 24h。只查最近/未来一周附近的至多 9 个日期，不按停机天数遍历。工作日周末自动跳至周一；这是计算层能力，实际 `schedule_task` 创建校验留 Step 4。

DST 的补充约定：

- 不存在的墙钟时刻（例如春季 02:30）跳过当日，不偷偷改成 03:30；
- 歧义墙钟时刻默认 fold=0，仅发生一次，不在 fold=1 再运行；
- 显式存储的首次 due 若指定秒/微秒或第二个 fold，尊重那个已确定的瞬间；之后按每天 HH:MM 规则计算。避免首次带秒的任务被直接跳过。

interval 用 UTC timedelta 的整数整除计算，保持原有周期相位；external_id 的 epoch_min 也用整数时间差，不靠浮点 timestamp 舍入。

## 迟到、幂等与唤醒

每个到期重复任务只选 **最近一个** 已错过的发生点：

- daily/weekdays：迟到严格小于 12h 才补，达到 12h 则跳过；
- interval：迟到严格小于 `min(2 × interval_minutes, 60)` 分钟才补；
- 无论补发还是跳过，都直接推进到 now 之后的下次，不逐次补齐历史；
- 单次提醒按设计没有迟到 TTL，长时间停机后仍排队一次并 fired，不把重复任务的过期窗口擅自套给单次提醒。

先 `insert_event`，再 fired/advance；中间故障可能留下“事件已提交、timer 未推进”。同一发生点重启再处理时 UNIQUE 拒绝再次插入，但仍修复 timer。运行前重新读取 timer，旧的 cancelled/fired/advanced 快照不会直接触发。

这是平台事件幂等，不是工具 exactly-once。运行未知仍由 Step 1 的 runs 恢复规则保守处理。旧的已排队事件不会被这个循环自动清理/合并；迟到规则不意味着整个长期队列或磁盘增长有上限。

`TimerLoop`：

- 接受 `now_fn`、`wait_fn`、`check_seconds`，默认最多等待 30 秒或更近的 due；
- 每步最多处理原 store 的 128 个到期项；若仍有到期项，下轮等待 0，交还事件循环后继续处理；
- 在查库前 clear wake，随后数据库读取/回调期间来的 wake 保持置位，等待时可立即观察；
- `stop()` 同时设置 stop/wake，立即打断等待；TaskGroup 在超时、停止、取消时取消并 join 两个子等待，不遗留任务，也不关闭借用的 store；
- 同一对象拒绝两个并行 run_forever owner；发生故障经固定 SafeFailure/Diagnostic 退出，不自动重试或重启，不输出原始错误。

`step()` 返回本次新插入事件数；仅新事件触发 on_event_queued 回调。**后续接入必须在启动恢复后主动扫 pending/wake Worker**，不能仅依赖新事件回调，否则崩溃前已经提交的事件可能漏唤醒。写入或回调故障也可能留下合法 pending 事件，不能据此重新生成业务操作。

## waiting 的隐私与取消

- t 行：pending 定时器；备注复用已有 `safe_preview`，过滤常见凭证/地址/路径并截断，非完整 DLP。
- m 行：pending/failed 分段所在的整组消息，一组一个编号，取整组最小 outbox id，部分已发送时编号仍稳定。
- **不 SELECT outbox.text，也不展示消息正文或 group_key**。这避免未来模型调用 list_waiting 时，意外获得 `/health` 等直查结果；消息只显示段数与状态。
- 某组包含 sent/sending/uncertain/obsolete/cancelled 分段时，显示不可取消；实际更新仍由 store 条件更新作最终判定，不以先前列表作为锁。
- 全 failed 组明确“不自动重试/未安排重试”；429 延迟 pending 显示 not_before 的当地时间，立即待发但无创建时间的记录不伪造创建时间。
- r 预留但不查询/取消审批；ID 严格验证和 64-bit 边界，不接受零、前导零、路径或 SQL 文本。
- 查询最多获取每类 101 个候选，返回最多 101 个（100 项 + 截断哨兵）；格式化最多展示 100 项，有剩余时明确提示。此限制不代表 SQLite 全库扫描时间或存储空间有上限，尚无分页 UI。
- t 取消后可通过注入 wake 通知定时循环，重复任务明确“后续不再重复”；不声称中止已经开始的一轮。m 取消整组未发送消息，不取消生成它的执行，也不撤回外部/未知投递。
- 成功取消已提交后若唤醒回调失败，仍是故障诊断，不会回滚已提交取消；后续重新查询状态，禁止据此重做业务操作。

## 离线验证

新增 **59 项**：时区优先级/回退、无效值脱敏、Madrid 春秋 DST、gap/fold、首次秒/微秒与显式第二 fold、工作日顺延、停机一周的最新一次/严格迟到边界、interval 上下界与相位、单次无 TTL、取消/旧快照、三类 timer 双写崩溃重启、插入失败不推进、128 项批次继续、无 lost wakeup、50ms 唤醒检查、假等待拨钟、停止/取消/超时清理、并行 owner 拒绝、固定故障诊断、waiting 整组/失败/未知/重试时间/截断与 ID 校验。

消息正文不读取由 SQLite authorizer 测试保证：禁止读取 `outbox.text` 后，查询与格式化仍成功。所有时间边界使用假时钟；等待使用注入函数或事件屏障，不等待真实 30 秒/3 秒，不调用真实网络/模型。

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_timers.py \
  src/tau_personal/tests/test_timer_loop.py src/tau_personal/tests/test_waiting.py
  59 passed (最终聚焦重跑 0.56s)
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
  392 passed (9.67s)
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
  2639 passed, 2 skipped (155.20s)
uv run mypy
  125 source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
  32 source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

两项 skip 仍是原 Windows/PowerShell updater。以上不证明真实模型遵从 SILENT、医疗质量、生产稳定性或长时间服务可靠性。

## 后续边界

下一步 Step 3 接入事件消费、可中断 3 秒合批、动态提示词、SILENT 判定与 main/isolated 双 Host。Step 4 才注册工具/配置开关，Step 5 才接入应用生命周期与 `/waiting`。当前用户还不能通过 Telegram 创建定时任务或运行 `/waiting`。

本轮未读取真实健康数据、会话、凭证，未启停/部署服务或推送；无关未跟踪笔记保持原样。入口仍是 `PYTHONPATH=src uv run python -m tau_personal`，未修改 wheel，新增包不自动进入原发行包。
