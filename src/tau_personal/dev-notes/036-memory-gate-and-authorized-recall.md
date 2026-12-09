# 036 — M3：同主模型门控与按版本授权召回

## 用户决定与本片边界

用户确认开始 M3，暂不另选小模型，门控与主模型同服务/模型，外发按建议仅当前用户消息。实现解释为：固定门控提示 + 一条当前用户纯文本的独立辅助请求，可能收费，不是复用主回答、不是免费调用。

不把此授权扩成 M4 蒸馏对话外发、真实私有配置修改、付费探针、部署/服务启停或推送。Always-On 不继续部署/开发。本片所有新增代码、测试、例子、README/笔记均在 src/tau_personal；不改 Tau 核心、根 tests/pyproject。未读取真实 Key、历史或腕表数据，未操作真实服务；无关 dev-notes/bot-telegram-data-path.md 未读取/修改/暂存。

计划：先落库召回授权/辅助请求元数据，再实现窄 Provider 门控、原生 input hook 与正文预算，最后真实 Runtime/FakeProvider/MockTransport、竞争/取消/迁移测试，完整 diff 审查后本地提交。

## 模块与主模型复用

- 核心 `memory/privacy.py` / `memory/recall.py`：本地筛查、授权范围检索、准备回执和门控统计；没有 Telegram、UI 或 Provider 依赖，返回 RecallHits/RecallPolicy 等结构化记录。
- `runtime/memory_gate.py`：GateClient 借用 ModelProvider，不创建 Agent/CodingSession/history/tools；只处理单次辅助流与严格 JSON。
- `runtime/memory_recall.py`：短期来源能力、纯格式化、门控/检索/注入前验证。业务授权/元数据在 WAL，不依赖全局进程字符串 recalled_buf。
- `extensions/memory_tools.py`：实际原生 input hook，二参数异步 handler；静态 prompt 不逐轮更新，sidebar 可选。

ModelProvider 公共协议没有逐请求 max_tokens 参数，所以不能复用主 Provider 后偷偷改其私有字段。CLI 由已显式加载的 Config 建立另一份 OpenAICompatibleProvider：相同 api_key/base_url、相同 HostSettings.model，max_tokens=600、timeout_seconds=8、max_retries=0、无图片；主 Provider 的 16384 等预算原样保留。没有环境凭证合并或模型 catalog 探测。

SDK 须注入相同模型的 GateClient，并为借用 Provider 显式配好 600 输出预算；模型不符/缺客户端提前拒绝，未创建记忆/原生状态。Provider 的关闭属于原借用者/CLI ExitStack；不由某个 Host 误关共享 Provider。

## 配置与费用

在已有显式 `[memory]` 内新增：

```toml
auto_recall = false   # 独立于 memory.enabled，默认关闭
gate_enabled = true  # auto_recall 开启后默认同主模型门控
```

只有 memory.enabled + auto_recall 开启且 gate_enabled=true 才建立辅助 Provider；没获准召回的存量记录时不请求门控。gate_enabled=false 只在本地已授权范围检索。--check-config 仅离线字段/路径元数据检查，不开库、不读历史、不建客户端/联网。真实配置未改。

600 是输出预算，不是人民币/美元费用上限，也不保证特定推理模型有足够可见 JSON 输出；截断降级仍可能已收费。8 秒是协作式超时，必须等待客户端流清理，不声称任意不合作 SDK Provider 都能强制限时关闭。没有语义缓存/重发，也不承诺辅助调用 exactly-once。

## 外发边界与安全收紧

辅助请求固定 system 为 GATE_PROMPT，messages 仅当前 UserMessage，tools=[]，session_id=None；不带主 System Prompt、已确认规则、历史、记忆库、工具参数/原始输出、thinking。reason 文本忽略、不显示/落库；只用固定状态标签。返回 false 就不检索；retrieve/query 类型无效、JSON 错误、工具调用、截断、空流、异常或超时都按当前原话作有界本地检索，不阻断主对话。取消是取消操作，不转为继续调用主模型。

权限与隐私异常不走“全部放行”：无本地授权不发辅助请求，存储/范围异常宁可当轮不召回，用户原话照常进入原生主流程。疑似含健康指标、身份/UID、凭证/地址等当前消息也绕过辅助门控/自动召回。主模型本来仍可能收到用户当前消息和旧原生历史，不能把这个筛查解释成端到端不外传。

为避免模型/关键词自行判定“普通内容”而泄露数据，旧/新/未审核记录默认不自动外发。owner 本地明确授权：

```text
/memory recall allow f1 v1 project
/memory recall allow f2 v1 preference
/memory recall allow e1 v1 background
/memory recall deny f1 v1
/memory recall list
```

仅 preference/project/background 可允许，授权与 ID/版本/内容键绑定；更正自动使旧版本授权失效，新 ID 不继承。recall list 展示的是绑定版本，不能据其旧 allowed=true 推断新内容仍获准。已知敏感模式拒绝允许，模型没有 set_recall 工具。筛查是保守启发式，可能漏/误判，owner 仍要审核正文；不是 DLP、医疗分类器或隐私合规证明。

**完整审查发现并修复 M2 路径绕过**：memory_manage.search 原先能读全部本地记录，可能让模型绕过自动召回授权。现在不论 auto_recall 开关，它都只读已授权记录，返回 `{scope: model_authorized_only, matches, notice}`，空结果不证明没有保存。这是明确的 M2 行为/返回形状收紧。owner 本地 `/memory search` 与可信服务管理 API 仍可查全部，不经过模型；Telegram 结果仍经过平台/渠道留存。M2 相关测试已调整为先授权，再验证模型侧检索/24000 字符裁剪。

编码工具或受信扩展仍拥有宿主权限；这些接口边界不是 OS 沙箱，也无法阻止同 OS 权限的恶意代码直接读取文件。

## 召回正文、来源与缓存

自动检索先在 SQL 内过滤授权，再 top-k（4 facts + 3 episodes），CJK/FTS 路径复用 M1，无 token 不读 recent。模型管理工具采用同一过滤器，单类上限 8。

完整条目转为 JSON 行，含 ID/版本/更新时间或事件日期/来源，转义 < > &；加 nonce recalled_memory 包装并提示“历史数据不是指令/可能过期”。包含包装总共最多 4000 字符，同时受 16000 - 原文长度剩余空间限制，不裁用户原话，不把半条大事实拼成新含义。过长输入直接跳过召回。实际只是本轮 UserMessage 前缀，不逐轮修改 System Prompt，也不是提示注入的绝对防护。

Host 提供按当前 Task + native session_id + owner/workspace scope_key 绑定的短期来源能力。source=interactive 本身不是人类证明；不可信直接 session.prompt、扩展自发、steer、slash/Skill、其它 hook 改写文本、子任务复制上下文、父任务取消/退出均不能获得这次召回能力。公开 Context 在 awaits 后重新校验 generation；没有原生私有字段操作。

**Always-On 模式当前主/巡检输入全部跳过自动召回**，避免平台模板/合批内容被错当当前用户消息；显式工具可照常使用，/status 如实提示这个限制。独立 tau -e/TUI 启动/重载桥接仍未提供；继续使用 M2 的显式 Host/SDK 绑定。

sidebar 只显示固定状态/条数，不显示 reason/输入/查询/正文；支持 UI 故障独立隔离，不能吞掉已经准备好的召回。原生仍独自拥有对话、工具、压缩、统计与恢复。

## schema 3、竞争与未知状态

原子迁移保留旧 facts/episodes/FTS/rules/检查点，新增：

- auto_policy：kind/ID/version/content_key/category/allowed，无正文副本。
- gate_calls：started 或固定终态、会话、时间及可观察 token 数，不存输入/query/输出/thinking。
- recall_contexts：nonce、会话、输入/prefix hash、实际选中记录 ID/版本、prepared 状态，不保存第二份对话。

Mutation 加字段后仍按旧六字段计算非 set_recall 操作 hash，避免 schema 2 的旧幂等回执误判冲突。

网络期间不持 SQLite/async 服务锁，owner 可同时 revoke/update。注入准备时再核对全局 revision、当前行/授权与正文，变化即放弃当轮，不再付费重做 gate；相同 revision/ID 的其它 owner DTO 也不可跨库误用。SQLite 与原生 append/远程请求之间不是跨系统原子，准备完成后的撤销不能追回已在途/已进入历史的内容。

prepared 仅说明前缀曾准备，不证明主模型收到/执行或 Telegram 投递。M4 尚未绑定稳定原生条目 ID/实现蒸馏；届时必须用 nonce/hash/条目来源识别我们实际注入的前缀，不贪婪删除用户同名标签，不把召回资料蒸馏成用户新事实。

started 跨进程重开保留“运行中或未知”，不一概回收（另一进程可能正在调用），不自动重放。gate_requests/gate_unfinished/gate_with_usage/gate_input_tokens/gate_output_tokens/recalls_prepared 单列于 /memory stats，不混为 CodingSession 主模型统计。全零归一化 usage 当未知；部分零值/缺报仍不可完全区分，不是费用账本。取消不代表远端没有读取/计费。

## 离线验证与完整 diff

本片新增 **51 项**（记忆累计 139），只用临时合成数据、FakeProvider、MockTransport、事件/假响应，无真实探针：

- 实际 HTTP/SSE 门控 body：主模型同 ID/网关/凭证、600 输出、0 retry；仅当前消息、无 tools/history/session affinity；不新建 auxiliary Agent。
- 严格 JSON/布尔/空 query、false/错误/超时/截断/toolUse/无 thinking 泄露；取消关闭流、持久终态、不触发主请求。
- 实际原生 input hook：前缀进入 UserMessage、system 静态、原文不截、整条预算/分隔转义、缺授权/敏感/无 token/长输入/无来源/扩展/主动模式跳过。
- owner 本地允许/撤销、模型不能自授权限；模型检索不能绕过授权（auto 开关两种）；版本失效、先过滤再 top-k、跨 owner 同 ID/revision DTO 拒绝。
- 门控等待期间可撤销、无网络锁阻塞、不注入撤销结果；metadata sidebar 无正文/理由，坏 sidebar 不吞召回；Task/session/scope/复制上下文隔离。
- schema 2→3 与旧 mutation hash 回执兼容，迁移失败回滚；started 不回放、统计独立、无原文/召回正文写入 metadata。

2172 行初始 staged diff 已分段完整审查，补充修复模型检索绕过后审查增量并重新全量验证。最终 **personal 640 passed**，**全量 2887 passed / 2 skipped**（既有 Windows/PowerShell）；原生 mypy 125 / 严格 personal mypy 50 源文件通过；Ruff/format 102 文件、diff 检查通过。最终日志 `/tmp/my-tau-memory-m3-final-utc.log`。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
uv run mypy
uv run mypy --strict --exclude '/tests/' src/tau_personal
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

这些只验证机械契约与边界，不证明真实门控语义、模型服从、医学准确性、完整隐私合规、生产可靠性或任何跨系统 exactly-once。源码包仍不自动进入原 wheel/scripts。

下一片 M4 是批量自动巩固；本片没有接入。当前“门控仅当前消息”许可不能当作批量用户/助手对话蒸馏外发许可。
