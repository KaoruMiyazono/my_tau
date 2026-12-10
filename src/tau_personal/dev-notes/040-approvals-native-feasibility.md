# 040 — P0：Approvals 原生可行性验证（离线）

## 授权、范围与结论

基线 `5dd16ff`。用户已批准 [039](039-approvals-and-multichannel-proposal-pending-review.md) 整体方案、D1–D12 与 P0→P7 顺序，允许每片离线测试、严格类型/格式检查、devnote 和独立本地提交。**D7 默认不自动调用模型解释**：先持久结果事件/原生 CustomEntry，再固定本地通知；后续主动提问或未来显式选项才请求解释。

**P0 通过当前公开 Native API 的受限可行性门槛**：在默认关闭自动压缩、已有非模型命名预设和明确托管合成工具的 profile 下，最终 execute 能获得真实 call ID 与改写后的最终参数；公开 `session.cancel()` + 消费原生流至 settle 可阻止后续模型请求与批次后续效果；无需等待主人回答即可归还执行 owner；公开 async `ExtensionAPI.append_entry` 可在原会话持久记录结果且不调用模型。

本片新增四份**测试专用**文件，更新方案批准/D7 状态、README 和本文。**没有改任何产品业务代码、数据库 schema、Host/Worker 实现、配置解析/示例或真实配置；没有安装审批产品开关/命令/规则表。** 不修改 Tau 核心、根 tests、pyproject 或外部采集器。未读真实凭证/对话/健康数据，未请求真实模型/Telegram，未启停服务，未推送。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 不读、不改、不暂存。

## 测试原型边界

- `tests/approvals_probe.py`：显式 ContextVar 绑定的 Probe、不可变合成调用快照、最终执行器、公开取消回调、结果 append 回调、测试 Host 分类薄桥。
- `tests/approvals_probe_extension.py`：仅作为显式 Extension entry point，导入 canonical Probe 模块，避免 Native 动态加载产生另一份 ContextVar。
- `tests/test_approvals_native_p0.py`：13 项原生正反例、恢复/回灌、默认行为和真实 Worker 验证。
- `tests/test_approvals_native_batch_p0.py`：4 项批次位置/多个受保护调用边界。

原型使用真实 CodingSessionHost prepare/adopt/prompt/close、ExtensionRuntime、原生持久条目和现有 Worker；Provider 全是 FakeProvider，状态/文件全在临时根，合成效果只写测试内存计数。没有复制 AgentHarness、伪造原生 ToolResultMessage 或访问原生私有字段。

ProbeHost 只重写公开 execute：原生流完成后，按测试侧结构化 pending 记录将其分类成合成结果，便于现有 Worker 继续。**这不是产品 ParkedOutcome/持久 park**；现有 Worker 仍把两个测试 run 标成 done，测试明确断言这一点。真实 parked CAS、卡片、ready 证明、超时/取消收尾改造留到 P4/P5。

FrozenCall 的 args-only digest 只是测试快照，不是 039 的完整上下文 envelope/hash，也不是批准凭证。直接调用 Probe.effect 是测试手动调度，不包含 owner 校验或执行 claim；不能作为任何可供模型调用的“批准 bypass”接入产品。

## 17 项验证与实际证据

| 场景 | 核对证据 |
| --- | --- |
| 公开取消 × 可选 terminate × 工具结果改写（4 项） | hook 确实无 call_id；两个 hook 依次改写参数，最终 execute 获真实 ID 和 FINAL/嵌套参数，原始 Assistant ToolCall 仍为 ORIGINAL；冻结副本不受返回 dict 的嵌套修改影响；pending 1、效果 0、Provider 仅首请求、agent_settled 1 次、所有 tool-call ID 有对应原生结果 |
| 普通 block（1 项反例） | 受阻调用未进最终 executor，但兄弟效果执行，Provider 自动继续到第 2 次；因此 block 不是硬 Park |
| terminate_one / terminate_all（2 项反例） | 仅一个 opt-in 时仍第 2 次模型请求；全批 opt-in 虽不自动继续，兄弟效果仍执行；因此 terminate 不替代取消/执行边界 |
| 冻结失败（1 项） | 合成拒绝不保存 pending、不执行任何效果；取消后不请求第 2 次模型；合成私有异常标记不进返回/原生消息 |
| probe off（1 项） | 合成允许路径照常执行并由模型继续，不产生 pending |
| 普通 Host 默认不加载（1 项） | 无 Probe/审批工具、无隐式 Extension/模型请求；memory 与主动模式保持关闭 |
| 恢复 + 直接保存调用 + CustomEntry（1 项） | 关闭再以同 native_id 公开恢复不请求模型；新登记的 raw 合成执行器接收保存的同 ID/最终参数，不再走改写 hook；append_entry 后原条目可读、再关开仍在；旧 ToolResult 完全不被替换；旧 generation append 回调拒绝；仅之后明确用户 prompt 才第 2 次 Provider 请求 |
| trigger_turn=False（1 项反例） | send_custom_message 只排队，没有新增持久条目/模型请求，关闭再恢复仍没有结果记录；不能用作无模型持久回执 |
| 真实 Worker 释放（1 项） | 主会话合成 Park 结束后，隔离巡检会话完成；两 native_id 不同、各 Provider 1 次、各 agent_settled 1 次、owner_answer 从未 set、pending 保留而效果 0；Worker 无故障 |
| ask 在批次首/中/末（3 项） | 后续效果都不执行，前序已执行效果保留；不是整批回滚 |
| 同批多个受保护调用（1 项） | 只冻结第一个；第二个受保护调用与末尾兄弟效果不执行，不暗中存整批等待一键批准 |

Cancelled sibling 仍可能出现 tool execution 观测事件/中断结果；检查的是 executor 的实际效果计数，不把“出现 start 事件”误判为已经执行业务，也不伪造“没有任何观测事件”的结论。

FakeProvider 预设内容不证明真实模型理解审批、不会编造或遵守权限。这里的硬证据是实际 Provider 调用次数、最终执行入口参数、效果计数、公开 settled/持久条目与恢复行为。

## 检查与完整 diff 审查

开发初次聚焦运行发现测试 timer fixture 使用非 canonical UTC/None repeat，按现有严格契约改为六位微秒 UTC 与空 repeat；未放宽业务校验。严格 mypy 初次发现公共 FakeProvider 导出、hook 签名和消息内容类型不匹配，改用明确导入、object + isinstance hook 签名、TextContent/message_text；无 type-ignore/关闭严格检查。

逐份审查四个新增测试/辅助文件以及方案批准增量：显式绑定/独立资源根、取消只使用公开 API、未按模型文字判断 Park、流 drain 后才归还 owner、restore 不回放、append 必须等待且重读公开条目、旧 generation 回调失效。再审 README、本文与最终 staged 路径/完整 diff，保留无关未跟踪文件。

最终离线验证：

```bash
PYTHONPATH=src uv run pytest -q -W error \
  src/tau_personal/tests/test_approvals_native_p0.py \
  src/tau_personal/tests/test_approvals_native_batch_p0.py
# 17 passed in 0.60s

PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
# 745 passed in 19.12s

TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 2992 passed, 2 skipped in 162.51s

uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 53 personal source files
uv run mypy --strict \
  src/tau_personal/tests/approvals_probe.py \
  src/tau_personal/tests/approvals_probe_extension.py \
  src/tau_personal/tests/test_approvals_native_p0.py \
  src/tau_personal/tests/test_approvals_native_batch_p0.py
# 4 additional strictly checked source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
# 115 files formatted
git diff --check
git diff --cached --check
```

最终 UTC 全量日志 `/tmp/my-tau-approvals-p0-final-utc.log`；两项 skip 仍是原 Windows/PowerShell updater 用例。个人目录网络禁止 fixture 继续生效。后续阶段须继续通过这些 API 契约测试；Native 若引入真实并行工具派发或改变取消/后处理，不能仅凭 execution_mode 元数据沿用本结论。

## 后续边界与下一片

P0 没有交付持久审批、owner/source ACL、规则管理、完整 envelope/hash、执行 CAS/unknown 恢复、r waiting/提醒过期、channel 中立库迁移或多通道 Service。默认开关仍未新增；原生 auto_compact/任意扩展组合未被宣称支持，不可把本片原型安装进真实运行。

Worker 证据使用现有 main/isolated 两条 Native 路由，不冒充任意 conversation/Web 多路由已实现。模型结果解释默认关闭已记录到 039；CustomEntry 是持久扩展数据，不等于结果已自动发送模型。

下一片 **P1：中立状态/DTO/Protocol 边界与兼容 re-export**，不改 schema/默认行为；之后依次 P2→P7，各片单独回归/审查/devnote/本地提交与汇报。真实部署、付费调用/对话批量外发和推送仍需另行授权。
