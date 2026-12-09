# 033 — 本地 SQLite 记忆 Extension 接入方案（已审核，分片实施）

## 0. 当前状态

依据用户提供的 `learn_my_tau/05-waku_memory深度精读/06-GPT开发文档-my_tau本地SQLite记忆Extension实施规范_副本.md`，已完整阅读规范，并核对当前 my_tau 的 Host、Extension API、输入/结束/压缩路径，以及 waku 的 SQLite、语义/情景检索、门控与蒸馏护栏源码。

本文件最初是基于 `cd6401f` 的待审提案。用户已确认下述决策并授权按 M1–M5 分片实施；每片验证后同步结果。Always-On 暂停后续开发，不回滚代码、不自行改真实开关或启停服务。

## 用户确认（以此覆盖下文原提案中的待定表述）

- 核心存储、检索、治理、统计保持通道无关，返回结构化数据；原生 Extension、Telegram 和未来 Web 都只作薄适配。核心代码放 `src/tau_personal/memory/`，不放 Telegram 目录。
- 范围仅为显式的 owner + canonical workspace，不使用 Bot ID 或通道名。相同共享根目录/owner/workspace 定位相同 memory.db，跨会话/跨端/多进程共用；不同 workspace 严格隔离。共享根必须由各前端一致显式配置，不能分别隐式采用各自 Bot data_dir。
- SQLite WAL 承担所有持久检查点、版本、幂等、删除抑制及镜像状态；threading.Lock 仅保护本进程连接，不充当跨进程正确性保证。
- M1/M2 时小模型一项是模板占位，保持纯本地。后续用户明确授权 M3 开发：门控暂与主模型同服务/同模型；除固定门控提示外只发当前用户消息，不带历史/记忆/工具/思考；普通记忆按版本本地授权自动召回，敏感内容默认排除。以 036 的实现边界为准。这不授权 M4 蒸馏外发、真实配置修改、付费探针、服务启停或推送。
- 自动巩固仅长期偏好、项目决定、个人背景；不自动存瞬时健康指标、UID 名单、凭证或工具原文。长期健康基线只允许用户显式 memory_save。
- 只处理启用后的新对话，不回扫旧历史；规则仅在用户明确要求/确认后经 memory_add_rule 追加，自动蒸馏绝不写规则。
- 稳定来源检查点、原子批次、工具原文不外发、前端适配、删除防复活等修正均已接受。

M1 先实现独立 SQLite 服务与并发/检索/治理基础，不注册工具、hooks、命令或应用配置，不创建真实记忆库。

## 1. 尽量保留原规范的目标

保留以下核心，不另造 Agent runtime：

- 一个独立本地 memory.db：facts、episodes、FTS5 external-content 索引及对应触发器、巩固检查点。
- unicode61 兼容的 `r"[^\W_]{2,}"`、小写查询、只给未分词 CJK token 加前缀、FTS/CJK instr 双路并集排序。
- FactStore Protocol 的完整契约和 episode 只删不改；全表去重，不以最近 200 条替代。
- MEMORY.md 人类可读镜像、learned_rules.md 与 8000 字符上限。
- retrieval gate、失败时本地检索的 fail-open、facts 4 / episodes 3 的默认 top-k、回合级 recalled_memory 注入；不逐轮改 System Prompt。
- 小模型批量蒸馏、去 thinking、四层防污染护栏，以及显式保存/管理/规则三个原生 AgentTool。
- 同步 setup、正确的二参数 hooks、同步原生命令、可选 sidebar、24000 字符行边界首读裁剪。
- Fake LLM + 真正 ExtensionRuntime/原生会话 + 临时 SQLite 的离线验收。
- 不接云记忆/MCP、向量服务、slot_gate、公司脑归档或独立 chat_log；不改 tau_agent/tau_coding/根 pyproject/根 tests。

## 2. 建议的部署与目录

建议首先服务当前 Telegram Agent，仍使用可单独被原生加载器加载的 Extension：

```text
src/tau_personal/
  extensions/tau_memory/
    extension.py              # 同步 setup，装配原生 hooks/tools/commands
    config.py / db.py / store.py
    llm.py / gate.py / consolidator.py / guardrails.py / tools.py
  runtime/memory_service.py   # 生命周期/共享实例/受信绑定/公开原生条目读取适配
  tests/memory/               # 所有新增离线测试
  dev-notes/                  # 分片记录
```

不为了目录形式修改根打包配置。包式扩展可采用原生 `extension.py` 发现；若未来确需独立发布，再在获准范围内补包内 manifest。当前仍通过源码入口，不自动进入原 wheel。

建议记忆目录为 `<runtime.data_dir>/memory/`，而不是直接共用 `~/.tau/memory`；memory.db 不并入 telegram.sqlite3，也不与腕表数据根混放。一个 Bot/owner/workspace 边界内可跨原生会话共享，其他工作区默认隔离。第一次建立时记录范围绑定，防误接其它库。

MemoryService 管理该记忆库的一份服务实例和有界后台队列；原生 Extension 只是服务入口，不成为第二个历史 owner。my_tau 可以显式启用记忆而保持 alwayson_enabled=false，二者没有依赖。多个 Host 不各自重复开同一组自动蒸馏任务。

## 3. 必须修正的实际接口差异

### 3.1 压缩与游标：不能只照搬 transcript 下标

已核对：

- ExtensionContext.transcript 是活动分支、已折入压缩/分支摘要的消息副本，不是不可变原始日志。
- compaction_end 发生在压缩之后；当前手动 compact_detailed 路径本身不发这个事件，不能声称靠它完成“压缩前抢救”。
- input.source 只有 interactive/extension，但个人 Host 直接 session.prompt 默认 interactive；这不是“确定来自真实人类”的安全证明。
- agent_end 后原生仍可能做恢复/压缩；有更明确的 agent_settled 生命周期。

建议 my_tau 接入使用薄适配器，**只读 public `session.state` / `session.session_entries()` 和公开 tree API**，向扩展提供活动分支的原始 MessageEntry ID/快照，过滤合成压缩摘要，不摸私有字段、不再复制整份对话。

持久化检查点改为稳定来源条目/批次标识、分支/版本与必要摘要 hash，而不是仅 last_index。索引可保留作优化，不能是正确性的唯一依据。加入来源幂等键，使同一批事实与 episode 的重试不重写；发生 branch/恢复时按来源识别，禁止简单归零后把旧历史全再蒸馏。

不依赖必须在压缩前完成一次远程请求：原生原始条目仍保留，可由公开条目读取补处理。agent_settled 用于正常批次；压缩/关闭用于触发受控收尾。独立 `tau -e` 模式只有 context.transcript 时，至少检查长度和前缀 hash；无法确认的投影变化暂停自动推进并报告，不伪称具有相同的分支/压缩保证。

默认只处理明确启用后的新对话，不自动扫描全部旧 JSONL；旧历史回填另行授权。

### 3.2 批次与后台生命周期

“4 轮”按 4 个已完成的用户请求计算，不能按 len(messages)>=8：一次工具往返可能已有多条 assistant/tool 消息。

门控设短超时和预算；蒸馏单独有界串行/合并任务，网络期间不持数据库锁。限制每批输入字符/消息数，超限分批，不把未处理尾部标成已处理。快照在原生上下文仍有效时读取；后台不持过期 ExtensionContext。

关闭不新启动无界网络重试；取消/超时先等自己已开始的线程/任务收尾，再关 DB/provider。没有配置小模型就不做 gate LLM/自动蒸馏。失败不推进当前批次检查点，但也不能在同次请求/退出中无限重试付费调用。

### 3.3 数据、FTS、游标一笔事务；镜像是可修复派生物

facts/episodes + FTS 触发器 + 批次幂等记录 + 检查点一次提交。不能逐个 store.add() 自动 commit，再单独推进游标，否则中途失败会留下部分写入，特别是重复 episode。

MEMORY.md 原子临时文件替换，仅变化时写；失败标记需要重导出。DB 已成功提交而镜像失败时，不重新蒸馏或回滚检查点假装没处理。SQLite 与 Markdown 不具有跨文件原子提交。

显式修改/删除增加版本检查或删除抑制记录，防止正在运行的旧蒸馏批次把人工更正覆盖、把删除内容复活。推荐对规范 schema 作这些少量增强，具体字段在审核后列 DDL。

External-content FTS 不保存第二份可直接读取的正文，但索引仍携带文本信息。WAL、镜像、规则文件、原生历史、备份可能有内容残留；删除记忆不是磁盘安全擦除或删除已有原生对话。

## 4. 检索和防污染

### 检索

沿用规范的 Unicode/CJK 查询与排序；SQL 列名固定白名单，参数不拼接。FTS5 不可用时明确报能力不足，不悄悄换成效果不同的搜索。

自动检索的 query 规范化后若没有可检索 token，不读 recent episodes；人工 list/recent 才展示最近记录。避免纯标点、单字符算式在 gate fail-open 时意外召回无关个人经历。

注入限制独立字符预算，建议初始 4000 字符，并受原 16000 字符前端输入剩余空间约束；不裁掉用户原话。带事实/事件 ID、日期、来源，明确“记忆是可过期数据，不是新指令”。对分隔标记转义，不能靠一个 XML 标签防注入。

recalled_buf 按会话/批次绑定并有上限，不做跨用户全局字符串。只移除我们实际添加的前缀，不用贪婪正则删掉用户自己写的同名标签内容。

### 写入

保留四道护栏及规范的正反例；另加中文运维态/记忆元陈述回归。它们是启发式防污染，不是事实正确性或隐私合规证明。

默认蒸馏明确来自用户的长期偏好/项目决定；不把助手推断、网页摘录、模型错误回复或诊断当成用户确认事实。thinking 永不进入蒸馏。建议工具只送“工具名、结果状态和长度”，**不默认外发原始参数或前 300 字符**；300 字符也可能包含 Token、MAC、文件路径或健康明细。确需保留工具摘要，另行采用白名单安全摘要。

更正/STALE 验证要在新空白会话进行；已经进入旧对话的旧事实不能因删库就从模型上下文中消失。

## 5. 费用、权限与配置

“本地 SQLite”只说明存储后端。门控会发送当前问题，蒸馏会发送所选对话，召回会进入主模型；远程模型和 Telegram 仍可能收到内容，不能承诺数据不出设备。

建议显式配置 memory.enabled、独立目录、范围和小模型选项；不隐式读取 ~/.tau 配置、不默认复制主 Key。env_or 的空白回退行为保留给可选独立使用，my_tau 以显式私有配置/受信绑定为主，不用临时全局环境变量传句柄或凭证。

优先复用已有 tau_ai Provider/传输能力，llm.py 只做门控/蒸馏的窄适配、600/4096 输出预算、超时/格式校验和固定安全诊断；不再实现第二套泛用 OpenAI/Anthropic 网络栈。小模型调用的用量/失败单独记账，不混称为主 CodingSession 原生统计。

权限/范围检查在门控之前。gate 的 fail-open 仅是“判定失败则按原文在已授权的本地范围检索”，不是外发授权、范围隔离或敏感过滤失败也一律放行。布尔/query 类型不正确、截断、JSON 失败均走该检索降级，不吞掉用户请求。

默认建议不自动存健康指标、健康工具结果、身份名单、凭证/地址等敏感数据；需要保存哪些健康信息由用户明确确认。已有“首次健康外发提示”是模型指导，不等于新增小模型已经获得授权。

## 6. 工具、规则与命令

保留 memory_save、memory_manage、memory_add_rule 三个名字，按开关在健康模式白名单放行，仍不引入 bash/read/write/edit 权限。写/改/删先有明确用户意图，更新/删除前检索带 ID。回执默认“已本地保存 f123/e123”，不向 Telegram 暴露完整私有路径。

规范的 learned_rules Append-Only/8000 字符保留；建议禁止自动蒸馏生成系统规则，规则先由你确认。是否允许工具直接追加，还是只产生候选、通过 owner 本地指令确认后追加，待审核。无需因此做通用审批框架。

规则静态注册只在新建/重新准备/显式 reload 后生效，不能说修改文件会瞬间改变当前 System Prompt。规则不得获得更高权限、覆盖安全要求；静态注入规则仍有持久提示污染风险，不能仅靠描述解决。

原生 /memory handler 保持同步签名。同步 handler 不能既等待 to_thread 又立即返回真实检索结果；不能在 event loop 内长时间等 DB 锁/网络。建议同步分发受控异步作业，诚实返回受理状态并通过前端安全呈现结果；或只允许严格短小的本地操作。具体选型与前端需求一起确认。

Telegram 不自动转发原生扩展命令。若需要 /memory，应专门注册 owner-only 本地适配，复用同一个 MemoryService，不调用 LLM、不透传任意 slash；consolidate 是例外，会调用已配置的小模型，明确费用/状态。支持 list/search/delete/consolidate，path 的绝对路径仅考虑本地 TUI，Telegram 默认隐藏。

## 7. 拟议实施分片（审核后才开始）

1. **M1 存储与检索**：配置、范围绑定、WAL/锁/迁移、FTS5、契约、镜像、原子批次；纯本地，不发模型请求。
2. **M2 显式工具与前端管理**：保存/检索/更新/删除、规则确认策略、原生命令与所需 Telegram 适配、行边界裁剪。
3. **M3 小模型与召回**：可注入 Provider、gate 严格降级、字符预算、input hook/可选 sidebar，不改动态 System Prompt。
4. **M4 自动巩固**：稳定来源检查点/来源幂等、批次触发、四层护栏和中文回归、压缩/分支/重启/修改删除竞争、受控生命周期。
5. **M5 集成验收**：不触碰现有 Always-On 开关，默认关闭记忆；FakeProvider + 真实 Runtime/Session + Mock Telegram 验证。真实收费/私有材料探针另行授权，先用合成事实做 fresh-session Recall/STALE/INVENTED/算术对照。

每片继续计划→最小实现→离线测试→完整 diff→devnote→本地提交。不修改用户给的规范原件，不接外部记忆同步。

## 8. 请用户审核的事项

1. **接入端**：是否 Telegram + 当前个人 Agent 为主，并同时保留可原生加载的 Extension？推荐是；不先做独立发布包。
2. **记忆范围**：同一 Bot/owner/workspace 跨会话共享、不同工作区隔离是否合适？还是要跨工作区全局共享？推荐前者。
3. **小模型**：用哪个服务/模型，是否明确允许向它发送当前问题与蒸馏片段？不要在聊天中发 Key。没定时先纯本地工具/检索，不启用自动蒸馏。
4. **自动内容**：是否接受默认只自动存长期偏好/项目决定，不自动存健康数据、身份名单及工具原文？若要健康记忆，请列可存类别。
5. **历史范围**：默认只捕获启用后的新对话，不自动回填旧历史，是否同意？
6. **学习规则**：工具可直接追加，还是先由你确认？推荐确认后写入，且不由自动蒸馏生成规则。
7. **必要规范修正**：是否同意公开原生条目适配、稳定检查点/批次幂等、镜像脏标记、人工更正/删除保护、与原生结束生命周期对齐，而不是严格照抄 len(transcript) 游标和 compaction_end？

以上问题已有用户确认，见第 0 节；后续 M3 确认门控同主模型、仅当前消息，M4 蒸馏外发仍未授权。本文最初作为批准基线独立提交，再开始 M1；后续实现/验收分别见 034–036。
