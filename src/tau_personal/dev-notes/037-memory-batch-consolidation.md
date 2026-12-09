# 037 — M4：新来源登记、批量自动巩固与未知调用保护

## 范围与授权

本轮 04 指令按 M4 离线开发执行，基线 `e34ff0a`。沿用 033 批准方案，未将 M3“当前用户消息门控”的许可扩展为批量对话外发许可。先规划来源证明/批次事务/默认关闭的辅助调用，再实施、离线测试、完整 diff 审查及本地独立提交。

全部变更在 `src/tau_personal/`，未改 Tau 核心、根测试、pyproject、外部采集器。无真实配置/凭证/历史/健康数据读取、付费请求、服务启停或推送；无关未跟踪 `dev-notes/bot-telegram-data-path.md` 未读取/修改/暂存。M2/M3 的本地提交没有借此推送。

`memory.consolidation_enabled` 默认 false。未来真实启用须先另外确认用户/助手文本外发范围与费用，再由操作者同时开启配置并传 `--allow-memory-consolidation`；SDK 需相同 model ID 的 ConsolidationClient 和 `allow_consolidation=True`。本片没有执行这些真实启用步骤。

## 最小实现与原生边界

- `memory/consolidation.py`：渠道无关、无 Provider 的来源登记/批次 claim 元数据，返回 TurnRecord/ConsolidationPlan；跨进程依赖 SQLite，不以 Python 锁保证幂等。
- schema 4 原子增加 consolidation_turns / consolidation_jobs / consolidation_claims；recall_contexts 增加 native_entry_id。scope 核验后才迁移，兼容 schema 1–3。旧数据/FTS/授权/检查点保留。
- `runtime/memory_consolidation.py`：借用 ModelProvider 的单次辅助 Client，以及绑定一个公开 CodingSession 的任务 owner；没有第二个 Agent、对话 runtime 或历史数据库。
- Host 在普通用户 prompt 前写入 session/父条目 ID/输入 hash；原生 generator 正常结束并完成 settle 后核对当前分支原始 MessageEntry。只有一个与原输入一致的用户消息、纯文本输入、正常无 tool_calls 的最终回答，才登记为完成请求。
- 工具多轮只算一次请求；slash/Skill、无登记的直接 session.prompt、改写/来源不明输入、失败/不完整请求、图片与超过 256 个原生消息的单请求保守排除。当前 Always-On 主/巡检模板均不建立 M4 owner。
- 仅使用公开 state.entries / active_leaf_id / model 等；这些 entries 是当前分支的原始路径，不是压缩后的 context.transcript/messages。CompactionEntry、BranchSummary 等合成内容不做事实来源。
- setup 仍早于 session_view，不能在 setup 读取 context.cwd；先显式绑定 owner，prepare/adopt 后才 attach 原生 session。不持有过期 ExtensionContext。

首次 opt-in 边界不重置。只有启用期间登记的新请求可入批，不回填其他历史。重启可核对“已有登记、原生结果完整但 completion receipt 遗失”的请求：校验用户 hash 和正常终止，只补元数据，不重新执行原生请求/工具，也不在 prepare 时调用辅助模型。多用户尾段或不完整结果保守排除，不臆断历史完成。

## 触发、预算、生命周期

默认四个完成请求触发；原生 compaction_end、显式 compact_detailed 成功、owner `/memory consolidate`、正常关闭可处理不足四个的来源。手动 compact 不依赖一个实际上不会发出的 compaction_end；原始条目仍在，无需压缩前抢救。

每批最多四请求、256 个消息 ID，JSON 输入不超过 24000 字符。按完整请求缩小批次，未选中尾部不推进；单请求仍过大则阻塞，不截断用户原话。助手单句超过 4000 字符省略，因为它不是事实证据。一次关闭等待当前任务后，最多再补一个有界批次，不声称清空所有来源。

每个原生会话一个受跟踪的后台任务，元数据准备与任务交接串行；运行中的重复唤醒合并，强制提示保留到下一次唤醒。提示本身不承诺崩溃恢复；持久来源仍在 WAL。正常对话不等待后台辅助网络，SQLite 锁也不跨网络。新建/恢复切换仍在串行 owner 操作内等旧会话收尾，不承诺切换零等待。成功后继续处理仍满四个请求的持久积压，不依赖再来一条用户输入；不足四个的尾部保留。关闭先阻止新唤醒，重复取消仍 drain 自有任务后再释放库/Provider。

CLI 复用已显式配置的主网关/凭证/model，独立输出预算 4096 tokens、30 秒、0 重试、禁图片，不改主 Provider。SDK 须自行确保同服务、借用 Provider 的预算与关闭；Host 核对 model ID 和运行时原生 model，但不能在不窥探私有配置的前提下证明 SDK Provider 的 endpoint 相同。没有真实模型探针。

## 外发内容与保守提炼

固定提炼提示 + 筛选后的新 user/assistant 纯文本 JSON；tools=[]、session_id=None。不带主会话 system/persona/规则、thinking、工具参数或原始工具消息。memory_manage 结果可供本地污染检查，但不作为工具原文上传。

已知敏感句在辅助请求前省略；已知“不要记住/仅本地”等拒绝句排除整轮。助手文本可能间接转述工具/历史，筛选不是完整 DLP、语义隐私证明或 OS 沙箱；不能保证排除全部派生敏感内容。真实外发前仍需独立授权，不把开发开关当许可。

召回只剥离自身前缀：nonce/session/前缀 hash/原输入 hash 全部核对，并绑定唯一原生用户条目。同一条目重复核对可幂等；复制、篡改、自写同名标签不作为可信新事实。没有贪婪标签删除，也没有把整个召回块当新用户原话。

首版刻意采用抽取式选择，不做自由改写式事实/事件生成：

1. 候选 content 必须等于源 user 的完整分句，不能截取否定句的肯定子串；须有 preference/project/background 线索，疑问句不保留。
2. 助手/工具不能充当事实证据；未知 category、结构错误、规则字段等不变成可写入指令。
3. is_ops_state / is_memory_state / restates / 全表精确去重四层过滤，补中文状态词、无空格中文数字日期回归；无数字的新决定不因名字重合被 restates 丢掉，Mem0 的产品名数字不等同数值事实。
4. 事件须引用通过检查且本批实际新写入事实的用户原句；重复/被删除抑制的事实不能换成事件复活。日期是源用户条目 UTC 日期，不猜世界事件起始日/本地健康日期。没有新事实，不自动产事件。
5. 不写 learned_rules；新 facts/episodes 仍默认未审核，不自动放行 M3 召回/模型管理搜索。

代价：常识问答、含糊确认、隐含决定及部分真实背景会漏提，必要时显式 memory_save。原句可核对不代表语义/真假/长期价值已验证。更正/删除抑制仍是精确 subject/date + 规范化正文指纹，不能承诺语义防复活。

M4 长助手文本测试发现共用 privacy 邮箱分支存在逐起点回溯成本；加局部词段左边界，并先做助手句长检查。增加长单词与中英文邮箱回归，不借此宣称完整 DLP。

## 持久事务与诚实未知

辅助请求前在 WAL 中原子登记 job started 与来源 claim；网络不持 DB 锁。唯一来源约束 + revision/checkpoint CAS 阻止两个进程为同一来源重复获得调用资格。started 是请求意图，可能尚未发出、正在执行或结果未知，不是收费/完成证据。

- 失败/超时/取消/格式无效不能伪装成空成功，不推进检查点。
- 已开始但失败或未知的来源 claim 不自动释放/过期接管；同分支后续会保守阻塞。当前没有重试/清除 claim 命令，先核对，再单独设计授权处置，勿手改 DB 猜恢复。
- 成功的空结果可以一次推进；本地无长期线索可直接提交空批次而无模型请求。
- 提交前再次核对源分支/hash 与库 revision；竞争治理或分支变动拒绝结果，不能撤回已发请求。
- facts/episodes、FTS、processed_entries、检查点、job done/usage、turn processed 一次提交；故障注入验证整体回滚。镜像失败仍沿用 dirty repair，不重新蒸馏。
- 已成功旧批次回执重放不复活后来删除的记录；取消清理也不把已提交 done 改成 cancelled。

SQLite、Native JSONL、网络并不跨系统原子，也不承诺任意外部修改竞态或跨系统 exactly-once。这里的 claim 不保证工具 exactly-once。Metadata 总量、全库镜像导出与永久未决 claim 的治理仍有成本，无自动配额/归档/人工重试入口。

`/memory stats` 分列 consolidation_turns_pending / consolidation_jobs / consolidation_unresolved / consolidation_requests / consolidation_with_usage / consolidation_input_tokens / consolidation_output_tokens。pending 含离开分支、处理中和阻塞的登记，不等于立刻可跑数；requests 是拟外发请求计数，unresolved 包括正在执行及未知/失败。归一化全零用量记未知，保留可见 usage（含无效 JSON/终止错误），与门控、原生 CodingSession 统计分开，不是完整账单。

## 薄适配与审查修正

原生同步 /memory 命令仍只排入本进程最多 8 项的临时异步队列；consolidate 明示可能异步调用辅助模型，状态通知不是成功回执。Telegram 仅复用当前已有 Host，不为巩固命令打开旧历史；沿用 owner 授权、suffix、去重、回压及渠道投递。ack/取消说明不再错误声称巩固绝不调用模型。其余本地管理命令不调用模型。

完整首轮 staged diff 2932 行已逐段审查；审查增量 291 行再次逐段检查，并复查后台积压续跑/关闭时先停唤醒的小增量。修正强制唤醒丢失、error 后不得接受 done、重复/抑制事实转事件复活，以及 SDK 同 model 不等于同 endpoint 的文档误述。随机 source ID 可能包含“92”，敏感值测试改核对 JSON 文本字段而非把 UUID 的偶然数字误判为泄漏。

## 离线验证

新增 M4 测试 **66 项**，覆盖原生 Host/Extension、四完成请求与工具迭代计数、默认关闭/权限前置、旧历史与直接 SDK 排除、缺 receipt/不完整来源恢复、原生压缩/分支共享前缀/分支变动、精确召回前缀、已知敏感/拒绝句、输入分块、空结果、错误/无效 JSON/超时/取消、重复取消关闭、并发强制唤醒、跨进程 claim、崩溃未知、原子回滚、旧回执、删除跨类型复活防护、schema 4 原子迁移与 MockTransport 预算/usage。

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
706 passed in 18.45s

TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
2953 passed, 2 skipped in 152.47s

uv run mypy                                      # 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal  # 53 personal files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal        # 109 files
```

两项 skip 仍为原 Windows/PowerShell updater 测试。完整 UTC 日志 `/tmp/my-tau-memory-m4-final-utc.log`。全部为临时合成来源/FakeProvider/MockTransport/自有一次性子进程，未开放外部网络。检查不证明真实模型遵循格式/语义、医疗准确、隐私合规、生产可靠或跨系统 exactly-once。

M4 离线切片到此；M5 综合验收尚未开始。真实开启、付费语义验证、部署及后续推送仍需另行授权。独立原生 TUI/`tau -e` 启动重载桥接及 Web 服务仍未提供，原 wheel 也不自动包含本目录。
