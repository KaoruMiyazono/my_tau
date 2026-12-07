# `my_tau` Always-On Agent V1 开发设计文档

> **文档用途**：本规格书面向代码实现（可直接作为 AI/工程师的实施蓝图），定义如何在**零侵入上游 `tau`** 的前提下，将 `src/tau_personal/` 从“被动响应式 Telegram Bot”升级为具备**主动定时唤醒、静默巡检、3 秒合批、每日健康简报与待办管理**的 Always-On Agent（V1）。
>
> **参考蓝本**：`waku-agent`（SQLite 状态机、本地时区重复定时器、防补发风暴、`SILENT` 静默协议、统一 `waiting` 视图）。

---

## 1. 目标、范围与架构红线

### 1.1 V1 交付范围（In Scope）
1. **持久化定时任务（`timers` 表 + `TimerLoop` 协程）**：支持单次提醒、每日/工作日重复（`daily` / `weekdays`，IANA 时区防夏令时漂移）、固定分钟间隔高频巡检（`interval`），带 12 小时防补发风暴与崩溃幂等。
2. **静默协议（`SILENT`）**：内部定时/巡检唤醒不发 `"已接收，等待执行"` 回执；模型返回空或 `SILENT` 时不写入 `outbox`，实现无异常零打扰。
3. **普通消息 3 秒合批（Batching）**：仅合并连续到达的普通 `prompt` 文本消息（`/命令` 不合批），支持停机瞬间打断并退回。
4. **回合级动态提示词（Turn-level Dynamic Prompts）**：根据事件类型动态包裹 `[...]` 元指令（普通定时 / 晨间日报 / 腕表巡检），不修改静态 System Prompt 以保持 Prompt Cache 命中。
5. **会话隔离策略**：
   - 个人提醒 & 每日日报 → 复用 Telegram 主会话（`session_mode = "main"`），保持上下文连贯；
   - 高频静默巡检（如每 15 分钟腕表状态巡检）→ 使用独立隔离会话（`session_mode = "isolated"`），避免刷屏撑爆主聊天上下文。
6. **统一待办视图与原生 Extension 工具**：实现 `waiting` 模块（`t<id>` 定时器、`m<id>` 待发消息，预留 `r<id>` 给未来审批），提供 Telegram `/waiting` 命令以及供大模型调用的原生 Extension 工具 `schedule_task`、`list_waiting`、`cancel_waiting`。

### 1.2 明确不做（Out of Scope）
- **不做 Approvals 审批门控**（留到 V3，但本设计预留 3 个零成本扩展点，见第 6 节）。
- **不做长期记忆检索/沉淀**（留到 V2）。
- **不改多线程模型**：继续保持 `tau_personal` 单线程 `asyncio` + 单连接 SQLite `ChannelStore`。
- **不重复造进程锁**：继续复用 `application/cli.py` 现有的 `process_lock`（`fcntl.flock` on `telegram.lock`）。

### 1.3 不可违背的工程红线（Hard Constraints）
1. **严禁修改上游代码**：`src/tau_ai/`、`src/tau_agent/`、`src/tau_coding/`、`pyproject.toml` 必须保持 0 改动；所有新增与修改全部位于 `src/tau_personal/` 与 `tests/`。
2. **CodingSession 仍是唯一对话历史 Owner**：SQLite 只存平台级事件/定时/投递/运行状态，绝不复制对话原文。
3. **保留双队列隔离**：`/watch`、`/health`、`/waiting` 等本地只读操作不经过大模型，不阻塞也不受 `agent_worker` 影响。
4. **安全诊断与隐私脱敏**：所有面向 Telegram/日志的异常必须走既有 `SafeFailure` / `Diagnostic`，绝不泄露异常栈、Token、API Key 或私密路径。
5. **时间与等待可注入**：`TimerLoop` 和 `Worker` 的时钟（`now_fn`）与等待函数（`wait_fn`）必须支持依赖注入，确保所有时间边界单测无需真实 `sleep`。

---

## 2. 总体架构与数据流

```mermaid
flowchart TD
    TG["Telegram Poller (app.py)"] -->|"source='telegram'"| EV[("SQLite: events 表")]
    TL["TimerLoop 协程 (runtime/timer_loop.py)"] -->|"source='timer', 幂等写入"| EV
    TDB[("SQLite: timers 表")] <--> TL

    EV --> W["Agent Worker (runtime/worker.py)"]
    W -->|"普通文本: stop_event.wait(3.0) 合批"| BATCH["合批 & render_turn_input()"]
    BATCH -->|"session_mode='main'"| MainHost["Main CodingSessionHost"]
    BATCH -->|"session_mode='isolated'"| PatrolHost["Isolated Patrol CodingSessionHost"]

    MainHost --> Ext["原生 Extension: watch_tools + alwayson_tools"]
    PatrolHost --> Ext
    Ext -->|"schedule_task / cancel_waiting"| TDB
    Ext -.->|"wake_event.set()"| TL

    MainHost --> SIL{"is_silent(reply)?"}
    PatrolHost --> SIL
    SIL -->|"是 (空或 SILENT)"| SKIP["静默结束, 不写 outbox"]
    SIL -->|"否"| OB[("SQLite: outbox 表")]

    OB --> SEND["Telegram Sender 协程 (app.py)"]
    SEND --> User["Telegram Owner"]

    AppCmd["/waiting | /watch | /health"] --> QW["Query Worker / 本地直查 (无 LLM)"]
    QW --> TDB
    QW --> OB
```

---

## 3. SQLite Schema 变更与迁移设计

文件：`src/tau_personal/channels/telegram/store.py`

保持现有 `meta`、`requests`（向后兼容旧数据）、`session_numbers`、`outbox` 四张表不破坏，在 `ChannelStore.__init__` 中新增以下三张表及索引（全部 `CREATE TABLE IF NOT EXISTS`，支持老库平滑升级）。所有 UTC 时间戳统一使用严格 ISO 8601 格式 `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`（保证 SQLite `TEXT` 字典序等价于时间序）。

### 3.1 新增表 DDL

```sql
-- 1. 统一事件收件箱：兼容 Telegram 用户消息与 Timer 内部唤醒事件
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,                    -- UTC ISO 8601
    source TEXT NOT NULL,                         -- 'telegram' | 'timer'
    external_id TEXT NOT NULL,                    -- telegram:<message_id> | timer:<id> | timer:<id>:<YYYY-MM-DD> | timer:<id>:<epoch_min>
    session_mode TEXT NOT NULL DEFAULT 'main',    -- 'main' | 'isolated'
    kind TEXT NOT NULL,                           -- 'prompt' | 'new' | 'compact' | 'resume' | 'timer'
    payload TEXT NOT NULL,                        -- JSON: {"text": "...", "note": "...", "timer_id": 1, "repeat": "...", "set_at": "...", "due_at": "..."}
    status TEXT NOT NULL DEFAULT 'pending',       -- pending | claimed | done | failed | cancelled
    UNIQUE(source, external_id)
);
CREATE INDEX IF NOT EXISTS events_status ON events(status, id);

-- 2. 定时任务表：支持单次、daily、weekdays、interval
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,                     -- UTC ISO 8601
    due_at TEXT NOT NULL,                         -- UTC ISO 8601：下次触发时间
    session_mode TEXT NOT NULL DEFAULT 'main',    -- 'main' | 'isolated'
    note TEXT NOT NULL,                           -- 给未来自己的指令/备注（支持 "Daily brief" / "Watch patrol" 前缀特化）
    idempotency_key TEXT NOT NULL UNIQUE,         -- 防重复创建（如 run:<id>:timer:0 或 cli:<uuid>）
    status TEXT NOT NULL DEFAULT 'pending',       -- pending | fired | cancelled（重复定时器始终保持 pending）
    repeat TEXT NOT NULL DEFAULT '',              -- '' | 'daily' | 'weekdays' | 'interval'
    interval_minutes INTEGER NOT NULL DEFAULT 0,  -- 仅 repeat='interval' 时 > 0（如 15 表示每 15 分钟）
    local_time TEXT NOT NULL DEFAULT '',          -- 仅 daily/weekdays 使用，如 '08:30'
    zone TEXT NOT NULL DEFAULT ''                 -- IANA 时区名如 'Asia/Shanghai' 或固定偏移 '+08:00'
);
CREATE INDEX IF NOT EXISTS timers_due ON timers(status, due_at);

-- 3. 运行记录表（V1 做幂等键与追踪，同时为 V3 Approvals 预留字段）
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,                         -- 'telegram' | 'timer'
    session_mode TEXT NOT NULL DEFAULT 'main',    -- 'main' | 'isolated'
    started_at TEXT NOT NULL,                     -- UTC ISO 8601
    ended_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',       -- V1: running | done | failed（V3 扩展: parked | expired | cancelled）
    event_ids TEXT NOT NULL,                      -- JSON int list, 如 '[12, 13]'
    pending_call TEXT NOT NULL DEFAULT '',        -- V3 Approvals 预留
    pending_hash TEXT NOT NULL DEFAULT ''         -- V3 Approvals 预留
);
CREATE INDEX IF NOT EXISTS runs_status ON runs(status, id);
```

### 3.2 `ChannelStore` 新增核心方法契约

| 方法签名 | 事务与状态语义 |
| :--- | :--- |
| `insert_event(source, external_id, session_mode, kind, payload, received_at) -> int \| None` | `INSERT OR IGNORE INTO events ...`，已存在返回 `None`（幂等去重） |
| `claim_next_event() -> EventRow \| None` | 事务内取最早 1 条 `status='pending'` 改 `claimed` 并返回 |
| `claim_batchable_prompts(session_mode: str) -> list[EventRow]` | 仅合并 `source='telegram' AND kind='prompt' AND session_mode=? AND status='pending'`，批量改 `claimed` 并按 `id ASC` 返回 |
| `mark_events(ids: list[int], status: str) -> None` | 批量更新 `events.status`（用于停机退回 `pending`、或结束标 `done`/`failed`） |
| `recover_events() -> int` | 启动恢复：对 `source='timer'` 的 `claimed` 行退回 `pending`；对 `source='telegram'` 的 `claimed` 行沿用 `my_tau` 保守策略标 `failed` 并排队一条重启中断提示（或按配置退回） |
| `start_run(source, session_mode, event_ids, started_at) -> int` | 插入 `runs` 行返回 `run_id` |
| `finish_run(run_id, status, ended_at, reply_text: str \| None, silent: bool) -> None` | 单事务更新 `runs.status`、`events.status`；仅当 `not silent and reply_text` 时写 `outbox`（`group_key = f"run:{run_id}:final"` 或 `f"run:{run_id}:failed"`），并将该 run 的 `progress` 消息标 `obsolete` |
| `insert_timer(...) -> int \| None` | `INSERT OR IGNORE INTO timers ...`，校验 `repeat`/`zone`/`interval_minutes` |
| `due_timers(now_iso: str) -> list[TimerRow]` | `SELECT * FROM timers WHERE status='pending' AND due_at <= ? ORDER BY due_at, id` |
| `next_timer_due() -> str \| None` | `SELECT MIN(due_at) FROM timers WHERE status='pending'` |
| `advance_timer(timer_id: int, next_due_iso: str) -> bool` | `UPDATE timers SET due_at=? WHERE id=? AND status='pending'`（带状态条件防覆盖并发取消） |
| `mark_timer_fired(timer_id: int) -> bool` | `UPDATE timers SET status='fired' WHERE id=? AND status='pending'` |
| `cancel_waiting_item(prefix: str, item_id: int) -> bool` | 乐观锁条件更新：`t` 更新 `timers`（`pending -> cancelled`），`m` 更新 `outbox`（`pending/failed -> cancelled`），`rowcount == 1` 返回 `True` |
| `patrol_session` / `remember_patrol_session(native_id)` | 读写 `meta(key='patrol_session')`，与 `current_session` 彻底隔离 |

---

## 4. 核心模块详细设计

### 4.1 模块 A：定时计算与唤醒引擎（新增 `src/tau_personal/runtime/timers.py`）

#### 时区与重复规则
- 支持 4 种模式：
  1. `repeat == ""`：单次闹钟，触发后 `status = 'fired'`。
  2. `repeat == "daily"`：每天在 `zone` 的 `local_time`（如 `"08:30"`）触发。
  3. `repeat == "weekdays"`：周一至周五（`weekday() in {0,1,2,3,4}`）在 `zone` 的 `local_time` 触发。
  4. `repeat == "interval"`：每隔 `interval_minutes` 分钟（最小 `5` 分钟，最大 `1440` 分钟）触发一次，默认 `session_mode = "isolated"`（适合每 15 分钟腕表健康巡检）。
- **夏令时防漂移**：`daily`/`weekdays` 严禁写 `due_at + timedelta(hours=24)`；必须通过 `datetime.combine(local_date, time(h, m), tzinfo=zone_of(zone)).astimezone(UTC)` 重新合成。
- **时区解析顺序**：显式传入 `tz` → 环境变量 `TZ` → `/etc/localtime` 软链提取 IANA 名称 → 回退固定偏移 `"+08:00"`。

#### 12 小时防补发风暴 & 双写崩溃幂等
- `LATE_HOURS = 12`（对 `daily`/`weekdays`）；对 `interval` 巡检，迟到窗口为 `min(interval_minutes * 2, 60)` 分钟（避免关机半天重启后疯狂补跑 50 次巡检）。
- **严格写入顺序**：
  1. 先计算 `external_id`：
     - 单次：`f"timer:{timer.id}"`
     - `daily`/`weekdays`：`f"timer:{timer.id}:{local_date_iso}"`
     - `interval`：`f"timer:{timer.id}:{int(occurrence.timestamp() // 60)}"`
  2. 若未超出迟到阈值，**先调用 `store.insert_event(...)`**（依靠 `UNIQUE(source, external_id)` 防止崩溃重发）；
  3. **再更新 `timers` 表**：单次调 `store.mark_timer_fired(timer.id)`；重复调 `store.advance_timer(timer.id, next_due_iso)`。

#### `TimerLoop` 异步协程
```python
class TimerLoop:
    CHECK_SECONDS = 30.0

    def __init__(
        self,
        store: ChannelStore,
        *,
        on_event_queued: Callable[[], None],      # 通知 Worker 有新事件到来
        now_fn: Callable[[], datetime] = utc_now,
        check_seconds: float = CHECK_SECONDS,
    ) -> None:
        self._store = store
        self._on_event_queued = on_event_queued
        self._now = now_fn
        self._check_seconds = check_seconds
        self.wake_event = asyncio.Event()
        self.stop_event = asyncio.Event()

    def wake(self) -> None:
        self.wake_event.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()

    async def run_forever(self) -> None:
        while not self.stop_event.is_set():
            # 关键：必须在查库前 clear，防止查库期间新 insert 的 wake 信号丢失！
            self.wake_event.clear()
            fired = self.step()
            if fired > 0:
                self._on_event_queued()
            sleep_s = self.sleep_seconds()
            if not self.stop_event.is_set():
                await _wait_any(self.stop_event, self.wake_event, timeout=sleep_s)
```

---

### 4.2 模块 B：回合级动态提示词与静默协议（新增 `src/tau_personal/runtime/turn_prompts.py`）

1. **静默判定函数**：
   ```python
   def is_silent(reply: str | None) -> bool:
       return (reply or "").strip().strip(".!。！").upper() in ("", "SILENT")
   ```
2. **动态提示词装配 `render_turn_input(events: list[EventRow]) -> str`**：
   - **普通 Telegram 消息**：多条合批文本用 `\n\n` 按时间正序拼接，不额外加冗长模板。
   - **普通定时提醒（`source == "timer"`）**：包裹 `TIMER_PROMPT`（附带 `set_at`、`note`，明确告知“若无需通知用户，请只回复单个词 `SILENT`”）。若为重复定时器，末尾追加 `REPEATS_HINT`（明确禁止模型自己再调 `schedule_task` 设下一次）。
   - **晨间健康/工作日报（`note` 以 `"Daily brief"` 或 `"每日简报"` 开头，不区分大小写）**：包裹 `BRIEF_PROMPT`：
     - 明确要求**只读操作**，先调 `watch_status` / `health_summary` 汇总今日与昨日数据；
     - 输出 6 行以内简明短消息，不要冗长标题和大段模板；如无异常可简短报平安。
   - **高频腕表巡检（`note` 以 `"Watch patrol"` 或 `"腕表巡检"` 开头）**：包裹 `PATROL_PROMPT`：
     - 调用 `watch_status`（必要时 `health_summary`）检查采集心跳、设备在线与明显异常；
     - **一切正常时必须仅回复 `SILENT`**（零打扰）；仅在发现离线超时、采集停滞或指标异常时输出简短告警。

> **架构要点**：日报和巡检的具体执行步骤全部保存在 `turn_prompts.py` 代码常量中，而不是写死在 `timers.note` 里；这样后续升级 Prompt 时，已创建的旧定时器会自动生效新版指令。

---

### 4.3 模块 C：调度器升级——3 秒合批、静默与会话隔离（改造 `src/tau_personal/runtime/worker.py`）

1. **引入事件驱动消费循环**：
   - 将当前仅消费内存 `asyncio.Queue[Job]` 的循环，升级为消费 `store.claim_next_event()` + `wake_event` 唤醒（`app.py` 收到 Telegram 消息写 `events` 后触发 `worker.wake()`，`TimerLoop` 写入定时事件后同样触发 `worker.wake()`）。
   - 保留 `/new`、`/compact`、`/resume`、`/cancel` 的既有语义和诊断反馈。
2. **普通文本 3 秒可中断合批**：
   - 当 `first = store.claim_next_event()` 满足 `first.source == "telegram" and first.kind == "prompt"` 时：
     - 等待 `stopping = await wait_for_batch(stop_event, timeout=batch_wait)`（默认 `3.0` 秒，单测可注入 `0.0`）；
     - 醒来后调用 `extra = store.claim_batchable_prompts(first.session_mode)`；
     - 若 `stop_event.is_set()`：立刻 `store.mark_events(ids, "pending")` 退回队列并退出，不硬开新 LLM 调用。
   - 对 `/new`、`/compact`、`/resume` 以及 `source == "timer"` 事件，**不做 3 秒等待**，立刻执行。
3. **静默与回执差异化**：
   - `source == "telegram"`：保留现有的 `ack`（仅在合批后发一次，或改为仅在首条消息时发一次，避免连发 3 条刷 3 条“已接收”）与进度提示 `progress`。
   - `source == "timer"`：**禁止发 `ack` 和 `progress`**；模型返回结果经 `is_silent(reply)` 判定：
     - 命中 `SILENT` → `store.finish_run(run_id, "done", ..., reply_text=None, silent=True)`，不写 `outbox`；
     - 非静默 → `store.finish_run(run_id, "done", ..., reply_text=reply, silent=False)`，写入 `outbox` 推送 Telegram。
4. **独立巡检会话（`session_mode == "isolated"`）**：
   - `Worker` 维护主 `self.host`（对应 `store.current_session`）和一个懒加载的 `self.patrol_host`（对应 `store.patrol_session`）。
   - 当执行 `session_mode == "isolated"` 的定时任务时，路由给 `self.patrol_host`：
     - 首次打开时用 `CodingSessionHost.open(..., session_id=store.patrol_session)`（不存在则新建并写入 `meta['patrol_session']`）；
     - 绝对不修改 `store.current_session`，保证主聊天会话上下文纯净；
     - 若巡检会话连续运行多次后接近上下文窗口上限，可在巡检任务结束后自动触发一次 `patrol_host.reset()`（或新开隔离会话替换 `patrol_session`），防止长期巡检撑爆 token。

---

### 4.4 模块 D：统一待办视图与原生 Extension 工具

#### 1. `src/tau_personal/runtime/waiting.py`
- 统一模型 `WaitingItem(id: str, when: str, what: str, status: str, repeat: str = "", zone: str = "")`：
  - `t<id>`：`timers` 表中 `status = 'pending'` 的行；
  - `m<id>`：`outbox` 表中 `status IN ('pending', 'failed')` 的行；
  - `r<id>`：**预留给 V3 Approvals**（V1 返回空列表）。
- 提供 `list_waiting(store)`、`cancel_waiting(store, item_id)`、`format_waiting_text(items, tz)`。
- 取消逻辑必须使用 `store.cancel_waiting_item()` 乐观锁条件更新，取消重复定时器时返回提示“已取消，后续不再重复”。

#### 2. `src/tau_personal/extensions/alwayson_tools.py`
遵循 [watch_tools.py](file:///Users/zhengzhiyong/Desktop/work/my_tau/src/tau_personal/extensions/watch_tools.py) 的完全一致风格，通过 `setup(tau: ExtensionAPI)` 注册 3 个原生 `AgentTool`：

| 工具名 | 参数 | 行为与防呆要求 |
| :--- | :--- | :--- |
| `schedule_task` | `when: str`（ISO 8601 本地时间，必填）、`note: str`（必填）、`repeat: "" \| "daily" \| "weekdays" \| "interval"`（可选）、`interval_minutes: int`（仅 `interval` 必填，≥5）、`isolated: bool`（可选，默认 `interval` 或 `"Watch patrol"` 为 `True`，其余 `False`） | ① 拒绝纯日期/过去时间/超过 1 年（处理 2 月 29 日闰年边界）；② 周末设 `weekdays` 自动顺延周一；③ 生成当前 run 的幂等键写入 `timers` 并立刻触发 `timer_loop.wake()`；④ 返回自然语言确认（含 `t<id>`），重复任务明确嘱咐模型不要再重复设 |
| `list_waiting` | 无参数 | 返回当前所有待触发定时器（`t<id>`）与待发消息（`m<id>`），格式化为人类可读当地时间 |
| `cancel_waiting` | `id: str`（如 `t3`、`m12`） | 调用 `waiting.cancel_waiting()` 原子取消，不存在或已执行时返回明确提示 |

#### 3. 上下文注入与 `host.py` 装配
- 新增 `src/tau_personal/runtime/alwayson_environment.py`（参考 `watch_environment.py` 模式），在 `CodingSessionHost._prepare()` 期间把当前 `store` 句柄（或 `db_path` + `wake_callback` + `current_run_id` 上下文）注入给 `alwayson_tools.py`，**绝不把数据库连接塞进系统环境变量**，使用进程内 `contextvars.ContextVar` 或模块级绑定上下文（单线程 `asyncio` 下天然安全）。
- 在 [host.py](file:///Users/zhengzhiyong/Desktop/work/my_tau/src/tau_personal/runtime/host.py#L159-L195) 中：
  - 将 `alwayson_tools.py` 加入 `extra_paths`（健康模式与编码模式均可用，前提是 `alwayson_enabled=True`）；
  - 在 `health_mode` 的 `allowed_tool_names` 白名单中增加 `"schedule_task"`、`"list_waiting"`、`"cancel_waiting"`，即：
    `frozenset({"watch_status", "health_summary", "schedule_task", "list_waiting", "cancel_waiting"})`。

#### 4. Telegram 命令集成（`src/tau_personal/channels/telegram/app.py`）
- 新增本地直查命令（不走大模型、不入 Agent 队列）：
  - `/waiting`：调用 `waiting.format_waiting_text()` 列出所有待办定时任务与待发消息；
  - `/waiting cancel <id>`：调用 `waiting.cancel_waiting()` 立即取消指定项（如 `/waiting cancel t3`）。
- 在 `Application.start()` 中启动 `self.timer_loop` 协程；在 `Application.aclose()` 中先停止 `timer_loop` 和 `poller`，再优雅关闭 `worker`（等待 3 秒合批立刻打断退回）、`query_worker`、`sender`。
- 更新 `HELP` 文本说明新增的 `/waiting` 及定时提醒能力。

---

## 5. 给 V3 Approvals 预留的 3 个零成本扩展点

本次 V1 **不实现任何审批逻辑**，但通过以下 3 个约定确保 V3 接入时**零重构、零删表**：
1. **`runs` 表已含 `pending_call` / `pending_hash` 字段**：V3 只需扩展 `runs.status` 枚举（加 `parked`/`expired`/`cancelled`）即可，不需要改表结构或重做 `outbox` 的 `run:{run_id}:*` 关联键。
2. **`waiting` ID 命名空间预留 `r<id>`**：V1 实现 `t<id>` 和 `m<id>`，`waiting.py` 的 `_TABLES` 映射天然为 `r` 留位。
3. **工具全走原生 Extension**：V3 只需新增一个 `extensions/approval_gate.py`，通过原生 `tau.on("tool_call", gate)` 拦截高危工具返回 `block=True`，无需改动 `Worker` 调度主干。

---

## 6. 建议实施顺序（分 5 步提交，每步可独立验证）

| 步骤 | 目标模块 | 核心交付与验证点 |
| :---: | :--- | :--- |
| **Step 1** | `store.py` | 新增 `events` / `timers` / `runs` 三张表与全部 CRUD/事务方法；确保老库无痛兼容、原有全部测试 100% 通过 |
| **Step 2** | `runtime/timers.py` + `runtime/waiting.py` | 完成 IANA 时区换算、夏令时防漂移、12h 防补发风暴、`TimerLoop` 协程、以及 `t`/`m` 统一查询与乐观锁取消 |
| **Step 3** | `runtime/turn_prompts.py` + `runtime/worker.py` | 接入 `events` 消费、3 秒可中断合批、`SILENT` 静默协议、动态提示词包装、以及 `main` vs `isolated` 双 Host 路由 |
| **Step 4** | `extensions/alwayson_tools.py` + `runtime/host.py` | 注册 `schedule_task` / `list_waiting` / `cancel_waiting` 原生工具，更新 `health_mode` 工具白名单与上下文绑定 |
| **Step 5** | `channels/telegram/app.py` | 接入 `TimerLoop` 生命周期、`/waiting` 命令、优雅停机联调与端到端回归测试 |

---

## 7. 确定性验收测试矩阵（GPT 必须编写并全部通过）

所有测试必须在 `tests/` 下使用假时钟 `now_fn`、假等待 `wait_fn` 和 Mock `CodingSessionHost`，**不发真实网络请求、不调真实 LLM**，总耗时 < 2 秒：

1. **单次定时器端到端**：插入 5 分钟后闹钟 → 拨快假时钟 5 分钟 → `TimerLoop.step()` 写入 `events` 并标 `fired` → `Worker` 消费并写入 `outbox`。
2. **重复定时器与夏令时（DST）**：设定 `Europe/Madrid` `daily` `09:00`，跨过夏令时切换日验证 `next_occurrence()` 转回当地时钟仍是 `09:00`（而非 `08:00` 或 `10:00`），且 `timers.status` 始终保持 `pending`。
3. **工作日顺延**：周五晚调用 `schedule_task(..., repeat="weekdays")` 传入周六 09:00，自动落到下周一 09:00。
4. **防补发风暴**：将假时钟一次性拨快 7 天（模拟关机一周）：
   - 若距最近一次错过点 < 12 小时 → 仅补发最近 1 次，历史 6 次全部跳过；
   - 若距最近一次错过点 ≥ 12 小时 → 0 次补发，直接把 `due_at` 推到未来下一次。
5. **双写崩溃幂等**：模拟 `events.insert` 成功但 `timers` 未更新时崩溃重启 → 再次执行 `fire_timer()` 不产生重复事件，`timers` 状态被正确修复。
6. **秒级唤醒无 Lost Wakeup**：`TimerLoop` 进入 30 秒等待后调用 `insert_timer()` + `wake()`，验证在 < 50ms 内醒来重算睡眠时间。
7. **`SILENT` 静默协议**：定时巡检事件唤醒后，Mock Host 返回 `"SILENT"` / `"silent."` / `""` → 验证 `runs.status == 'done'` 且 `outbox` 新增 0 行，且未发送任何 `ack`。
8. **3 秒合批与停机退回**：
   - 同一会话 3 秒内连续写入 3 条普通 `prompt` → 合并为 1 次 Host 调用（文本按序拼接）；
   - 普通 `prompt` 后紧跟 `/new` → 不把 `/new` 混进合批；
   - 在 3 秒等待期间触发 `stop_event.set()` → 立刻打断等待并将已 `claimed` 事件全部改回 `pending`，不触发 Host 调用。
9. **会话隔离**：触发 `session_mode='isolated'` 巡检任务 → 验证仅操作 `patrol_session`，`store.current_session` 保持不变。
10. **乐观锁取消**：对 `t1` 执行 `cancel_waiting("t1")` 成功返回并标 `cancelled`；若 `t1` 已被并发标为 `fired`，再次取消返回失败提示（不覆盖 `fired`）。
11. **工具防呆**：`schedule_task` 传入过去时间、纯日期、超过 1 年、2 月 29 日闰年加 1 年均按预期处理。
12. **老库向后兼容**：打开一个只有旧版 4 张表（`meta`/`requests`/`session_numbers`/`outbox`）的 SQLite 文件启动 `ChannelStore`，验证自动建新表且旧数据完好无损。
