# 集成深度复盘：扩展 / AgentHarness / CodingSession 三条路

本文记录 2026-12 源码研读后对"personal agent 该在哪一层接入 Tau"的完整分析。结论不是事后装饰：它直接回答"当初是否应该用扩展实现 Telegram bot"和"现在是否值得把 Telegram 前端从 `AgentHarness` 换到 `CodingSession`"两个问题。

依据：阅读 `src/tau_coding/extensions/`（loader.py、api.py、runtime.py、provider_registry.py）、`src/tau_coding/cli.py` print 模式、`src/tau_coding/session.py` 公开签名。**只读分析，未改代码、未跑测试**；行为以源码和测试为准。

## 结论（三句话）

1. **Telegram bot 不适合做成扩展**——它会话生命周期、压缩策略、投递语义都是宿主主权，扩展 API 刻意不给。
2. **`tau_personal` 走"独立前端直接组合 `AgentHarness`"没有走错**——Tau 自己的架构声明（`README.md`：`TUI = one possible frontend`、`Frontends consume events`）就把 Telegram UI 定义为合法的第二个前端，而不是扩展。
3. **真正的岔路口在下面一层**：`AgentHarness` vs `CodingSession`。若目标是"少写代码、跟进上游"，切 `CodingSession` 成立且有现成样板（print 模式）；若 C1/C2 定制策略本身是目的，维持现状。

## 一、为什么扩展装不下这个 bot

逐条对照 `bot` 分支功能与 `ExtensionAPI` 实际给什么：

| bot 功能 | 扩展 API 能力 | 判定 |
|---|---|---|
| `/new` 开新会话、多会话存储、resume | 无任何会话生命周期入口；`send_user_message` 只能投递到*当前*会话 | ❌ 宿主主权 |
| C2 压缩（摘要生成、异常感知压缩、`/compact` 策略） | 只有 `compaction_start/end` **观察**事件，不能替换策略 | ❌ 宿主主权 |
| Worker：有界 FIFO、持久去重、失败隔离 | 扩展内存状态 `/reload` 即清零；运行循环归宿主 | ⚠️ 只能寄生 |
| 持久化 journal、断点恢复 | 只有 `append_entry` 自定义条目 | ⚠️ 不够 |
| Telegram 收发、`/help` `/status` | `send_user_message` + `tau.on("message_update"/"turn_end")` + `register_command` | ✅ 舒适区 |

支撑这个边界的源码证据：

- `set_ui_bridge()` 的调用方全部是核心代码（`tui/app.py:5527`、`cli.py:1068/1362`、`session.py:891/2758`）；`ExtensionAPI`/`ExtensionContext`/`ExtensionUi` 上没有安装口——**前端主权（产权证）在宿主**。
- `ExtensionGeneration`：`/reload` 作废旧代所有 API 句柄；扩展被设计为"寄生的进程内房客"。
- `InputEvent.source="extension"` 说明扩展驱动的回合是预期用法，但那只覆盖"往当前会话喂消息"，不覆盖"拥有会话"。

## 二、三条集成路径

| | 扩展（in-process 房客） | 独立前端 + `AgentHarness`（现状） | 独立前端 + `CodingSession` |
|---|---|---|---|
| 会话生命周期 | ❌ 宿主管 | ✅ 自有 | ✅ `new_session()/resume()/branch_to_entry()` |
| 持久化/恢复 | ⚠️ 仅 `append_entry` | ✅ 自写（G2） | ✅ 继承（`SessionStorage` 注入） |
| 压缩 | ❌ 只读观察 | ✅ 自写（C2.x） | ✅ 继承（`compact()/compact_detailed()`） |
| 上下文预算/`/status` | ⚠️ 部分 | ✅ 自写（C1） | ✅ 继承 |
| 斜杠命令 | ✅ `register_command` | ✅ 自写 | ✅ `handle_command()` |
| 运行中插话/排队 | ✅ steer/follow_up 事件 | ✅ 自有 Worker | ✅ `queue_steering_message/follow_up_message` + 自有 Worker |
| 学习收益 | 低（调 API） | **高（驾驭核心）** | 中 |
| 与上游 Tau 的重合维护 | 无 | 高（persistence/C1/C2 与核心重叠） | 低 |
| 定制压缩策略 | 不可能 | **可能** | 受限于 CodingSession 的实现 |

## 三、关键样板：print 模式就是"无头前端驱动 CodingSession"的参考实现

`cli.py::run_print_prompt` 演示了完整嵌入循环（无 TUI、无交互）：

```python
prepared = await prepare_coding_session(CodingSessionConfig(
    ...,
    trust_override=...,          # 无头必填，否则卡交互式 trust 提示
    extensions_enabled=...,      # 可整体关闭扩展加载
    storage=...,                 # 注入 SessionStorage
))
session = await prepared.adopt()
session.extension_runtime.set_ui_bridge(StderrUiBridge())   # 无头桥
await session.emit_pending_session_start()
async for event in session.prompt(prompt):                  # ★ 驱动 = 消费事件流
    renderer.render(event)                                  # ← Telegram 版把这里换成 tg.send
await session.aclose()
```

TUI 是"一个长活会话多轮 prompt"的活例，说明不必像 print 模式那样每条消息开关会话。

## 四、若切 CodingSession：保留 / 删除 / 坑

**保留（平台问题，Tau 不管）**：

- `channels/telegram/` 全部：long polling、owner-only、reply outbox、UTF-16 切分——这是本次 fork 最有资产价值的部分
- Worker 的 durable 去重、outbox、重启语义——`steer/follow_up` 队列只覆盖"运行中排队"，跨重启投递语义仍是自己的
- chat_id ↔ session 映射、单文件配置（可评估复用 `provider_config`/`credentials.py` 减一部分）

**可删除/替换**：`persistence/`（G2）、C1 预算（`context_window.py` 已有）、C2 压缩（`compact()` 已有）、模型能力解析（`models_dev`/`provider_catalog`）。

**四个坑**：

1. `trust_override` 必须显式给，否则无头启动卡交互提示
2. 不要并发调用 `session.prompt()`；多会话 = 多实例（各加载资源，偏重）或维持 owner-only 单会话
3. `handle_command` 中 `/local`、`/sidebar` 是 interactive-only，Telegram 版需同款拒绝逻辑
4. 诊断仍然只给人看：`session.resource_diagnostics` 需要自行转发到 Telegram/日志（`notify` 在 `StderrUiBridge` 下只进 stderr）

## 四点五、切换后扩展通道重新打开

切换 `CodingSession` 后，之前“扩展路线装不下”的结论需要重读：它否定的只是拿扩展当地基。地基有了，扩展就从“错误的承重墙”变成“合法的装修”：

- **怎么挂**：`CodingSessionConfig` 自带 `extension_paths` / `extensions_enabled` / `project_extensions_enabled` 三个开关（session.py:403-405）；print 模式原样透传。
- **宿主专属权力回归**：`set_ui_bridge` 挂在 `ExtensionRuntime` 上（runtime.py:837），宿主可自写 `TelegramUiBridge` 把 `notify`/自定义消息路由进 Telegram outbox——print 模式的 `StderrUiBridge` 就是“宿主自选桥”的示范。
- **值得 DIY 的**：个人工具（`register_tool`）、持久上下文注入（`add_prompt_guideline`/section，即轻量记忆）、`compaction_start/end` 观察通知 Telegram、自定义消息渲染器。
- **三条红线不变**：压缩策略不可替换（要定制仍需改核心，加深与上游分叉）；scheduler 不要写成扩展（`/reload` 作废 generation、进程内状态清零，主动触发维持 host 侧第二 producer 进 worker）；扩展无持久状态（去重/outbox/记账留在 host）。
- **fork 维护红利**：能力优先用扩展挂，核心只留必须改的，pull 上游时分叉最小。

## 五、决策指引

- 目标 = 学习 coding agent 内部构造 → **维持现状**（`AgentHarness` 直驾的学习收益是这三条路里最高的，且 C2"异常感知压缩保留确定性证据"这类定制策略只有这条路做得到）
- 目标 = 长期低维护的个人产品、希望自动跟进上游会话/压缩改进 → **切 `CodingSession`**，按第四节做减法
- 目标 = 只给 Tau 加个 Telegram 通知/快捷入口，不动会话语义 → 这才是**扩展**的舒适区
- 无论哪条路：Telegram 作为"第二个前端"的定位本身是对的，不要因为"扩展做不到"而回头怀疑这一定位

## 相关文档

- 执行计划与各切片：[`bot-vibe-coding-plan.md`](bot-vibe-coding-plan.md)、G1–G5 系列
- 与本文重叠最需要重估的部分：[`bot-g2-sessions.md`](bot-g2-sessions.md)、[`bot-c1-context-budget.md`](bot-c1-context-budget.md)、[`bot-c22a-summary-generation.md`](bot-c22a-summary-generation.md)、[`bot-exception-aware-compaction.md`](bot-exception-aware-compaction.md)
- Tau 扩展系统阅读笔记（宿主仓库 learn 目录）：`tau_coding-extensions-api.py-阅读报告.md`、`tau_coding-extensions-整体架构与调用链.md`
