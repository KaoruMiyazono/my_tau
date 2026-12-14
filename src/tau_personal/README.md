# Telegram + Tau CodingSession：编码 / 腕表采集与分析

本分支 `personal-coding-session` 从最初 fork `3931dc8` 开始；旧 Harness 方案完整保存在个人 `origin/bot` 的 `fe107e2`。这里不是将旧实现改名后复制回来。

## 边界

```text
Telegram HTTP / authorization / durable requests + delivery
  ├─ Agent owner: default FIFO / opt-in durable events (1 active + bounded pending)
  │   → native main / isolated patrol CodingSession
  │     → tools / sessions / context / compaction / extensions
  ├─ opt-in TimerLoop → same durable events (never another Agent)
  └─ local query queue (1 active + 8 pending)
      → watch_status / health_summary / waiting (no LLM; waiting cancel changes platform state)
```

所有新增实现、测试、示例和逐步 devnote 都在 `src/tau_personal/`。不改 `tau_ai`、`tau_agent`、`tau_coding`、根 tests、pyproject 或上游文档。用户目录、真实配置/凭证、旧 session 不属于代码迁移。

## 被动 Web SDK（独立于 Telegram 产品配置）

`runtime.passive_web.PassiveWeb` 复用同一 Service / PlatformStore / 单 Worker 与 Native
CodingSession；显式 `passive=True` 拒绝 TimerLoop、审批、排程工具和已排队的主动任务。
`HostSettings(web_read_tools=True)` 只装配 `x21_status` / `x21_trend`，不装配通用
bash/read/write/edit、外部扩展、skills 或自动 compaction。没有后台巡检、推送或自动记忆。
这是 source-only SDK；普通 wheel / 原 Telegram TOML 不会自动启用 Web。

HTTP 适配器必须先验证独立 owner 凭据；SDK 本身不是 HTTP 鉴权。
每个用户新请求须有唯一 key；重复 key 不重建模型请求，Native 独占对话历史。
SSE 可转发 public `TextDeltaEvent`，不转发 thinking / 工具参数与结果；最终结果覆盖有界增量。
浏览器断开不取消已受理的执行，不自动重连/重发；固定路由取消仍等待 Native drain。
平台不会把浏览器收到内容视为已确认，允许用户显式读取已保存结果，不是 exactly-once。

新的健康查询默认关闭，须对该已受理请求显式 `allow_health=True`；模型文本不能授权，
重复提交不能升级授权，重启不恢复查询许可。**已有 Native 历史中的数据仍会随继续请求发送**；
需要隔离时新建会话。只读回调仍有宿主权限，不是 OS 沙箱 / DLP / 医疗或生产验收。
服务关闭在 Native/读取收尾后撤销回调；不拥有采集器。详见 devnote 048。

## 目录

```text
src/tau_personal/
  __init__.py / __main__.py  # SDK 导出与稳定模块入口
  application/              # CLI、显式配置、统一 async Service/Dispatcher、启动资源
  runtime/                  # native host、单 owner Worker、采集子进程/服务监督
  alwayson/                 # 中立平台 owner、V3 迁移/路由、审批存储基础与小型 Protocol
  channels/telegram/        # Source 鉴权/解析/poll、Sender、HTTP/分段、兼容 façade
  memory/                   # 通道无关 SQLite 记忆服务（分片接入中）
  examples/                 # 公开配置示例
  extensions/               # 原生 ExtensionAPI 装配的只读腕表领域工具
  prompts/                  # 显式配置加载的中文健康人格 Markdown
  resources/skills/         # 标准原生 SKILL.md
  tests/                    # 全部新增离线测试
  dev-notes/                # 每个切片的计划、决策与验证
```

`CodingSessionHost` 等包级导出和 `python -m tau_personal` 保持不变；原来平铺的内部模块路径已调整，不保留一堆根目录兼容壳。私有配置和运行数据无需搬动，日志/schema 不因目录整理变化。历史 S1–S6 笔记中的平铺文件名以 [S7](dev-notes/007-package-layout.md) 为迁移对照。

## 分步计划

1. **S1**：固定边界、启动/测试方式及验收清单。
2. **S2**：薄 CodingSession host；native prepare/adopt、工具、会话恢复、compact、非交互扩展、隔离资源根。
3. **S3**：仅渠道层的 Telegram HTTPS 客户端与 SQLite inbox/outbox。禁止不明效果自动重做。
4. **S4**：owner-only frontend、有界 FIFO、cancel/new/compact/status、显式配置与 CLI、进程锁。
5. **S5**：离线端到端和故障验收、完整回归、使用文档。

每步执行前说明目标，每步写 `dev-notes/NNN-*.md`，验证后独立本地提交。新分支不自动推送；用户明确要求的旧成果同步已经完成。

## 本地记忆：M1/M2/M3 已实现，自动召回默认关闭

批准方案见 [033](dev-notes/033-memory-proposal-pending-review.md)，M1 记录见 [034](dev-notes/034-memory-storage-and-retrieval.md)。核心位于 `memory/`，不依赖 Telegram/TUI 业务、Provider 或模型调用，返回 `Fact` / `Episode` / `Checkpoint` / `BatchResult` / `MemoryStats` 等结构化数据，供原生 Extension、Telegram 和未来 Web 薄适配复用。

M1 完成存储服务；M2 接入原生 Extension、三个工具与 Telegram 本地命令，记录见 [035](dev-notes/035-memory-explicit-tools-and-adapters.md)。M3 门控/召回见 [036](dev-notes/036-memory-gate-and-authorized-recall.md)，M4 批量巩固见 [037](dev-notes/037-memory-batch-consolidation.md)，M5 集成验收见 [038](dev-notes/038-memory-integrated-acceptance.md)。**记忆、自动召回、自动巩固分别默认关闭，不回扫旧历史**。按用户确认，门控暂用主模型同服务/同模型，额外独立请求可能收费。真实配置本轮未修改。

在私有配置中可由操作者显式设置（不是运行授权）：

```toml
[memory]
enabled = true
root = "~/.tau-personal-shared-memory"
owner = "my-logical-owner"
```

workspace 取 runtime.cwd；共享根须在工作区/腕表数据根之外。配置检查只校验字段和路径元数据，不开记忆库。启用后应用通过线程打开服务，Agent Host 借用同一 MemoryRuntime；独立 SDK Host 可由 HostSettings.memory 提供 MemoryConfig，自行管理服务关闭。健康白名单增加 memory_save / memory_manage / memory_add_rule，仍无编码工具。

原生 Extension 通过显式 MemoryBinding 装配，setup/命令保持同步、SQLite 全部异步 offload；不猜 owner、不读全局 env/凭证。不提供“直接 tau -e 后自动读取 ~/.tau/memory”的隐式启动行为；没有绑定会拒绝加载。原生 TUI 的独立启动/重载桥接尚未提供，SDK 需先验证目标 cwd，再在 memory_environment 下准备会话，并拥有 MemoryRuntime 生命周期。这不是已经发布的独立 TUI 插件包或 Web 服务。

三个 AgentTool 的保存/更新/删除要求用户明确意图；这是工具描述指导，不是通用自然语言意图证明。更新/删事实必须带搜索返回的 version。规则采用更强的候选确认：memory_add_rule 只建 p 编号候选，模型没有确认工具；owner 核对后亲自用本地命令确认。后台蒸馏没有写规则入口。代码/受信扩展仍拥有宿主权限，不能把该流程当 OS 沙箱。

Telegram 和原生 /memory 支持：

```text
/memory list
/memory search 关键词
/memory stats
/memory save 主题 | 正文
/memory delete f12 v2
/memory delete e3
/memory rule 单行规则
/memory rules
/memory confirm p1
/memory cancel p1
/memory consolidate
```

consolidate 仅请求已有当前 Host 巩固已登记的新来源；须单独启用并授权，可能异步调用辅助模型，受理不等于成功。没有当前 Host 时不打开旧历史。其余命令在本地执行，不调用模型。Telegram 不提供绝对路径命令，也不透传任意扩展 slash；沿用独立本地队列授权/去重/投递，不入原生对话，但结果仍留在 Telegram/outbox。Native 同步命令只返回“已排入本进程临时队列”，实际结果异步通知；最多 8 项，退出不恢复/重做，headless 无通知 UI 时请用工具/Telegram/服务 API 查询，不将受理当成功。

规则候选/确认、幂等结果和统计新增项均在 WAL。schema 1 原子迁移到 2，保留 M1 数据/检查点。单条规则至多 2000 字符、待确认至多 128 条，确认规则含标题/换行总共不超过 8000 字符；规则正文只逻辑追加、不提供自动修改/删除。learned_rules.md 是 SQLite 已确认规则的可修复镜像，不自动导入手写旧规则；编辑镜像不是修改权威规则。达到上限需另行授权治理，不能靠后台自行清理。

确认规则只在重新准备新/恢复会话时静态加载；不热改当前 System Prompt。写操作使用持久幂等键，重复旧调用只回历史回执，不复活已删记忆；新的调用编号不代表同一意图去重。平台 DB、记忆 DB、原生历史与远程效果不跨系统原子，不承诺工具 exactly-once。运行未知/取消后先查询，不自动重做。未来 Web 可直接使用 MemoryService/Mutation/MutationResult 等结构化接口，鉴权/幂等请求 ID/速率限制必须由其可信适配层提供。

相同共享根 + owner + 规范化 workspace 路径定位同一 `<root>/<scope SHA256>/memory.db`。所有前端必须采用一致的共享根和 owner 映射；不同工作区/owner 分库，并验证库内绑定。owner 来自受信授权映射，不能直接信任 Web 请求体或自动取 Bot ID。此层不是身份认证或 OS 沙箱；移动 workspace 会形成新范围，不自动搬迁旧库。

SQLite WAL / FULL / 3000ms busy timeout，单服务线程锁保护连接；跨进程依靠数据库事务而非 Python 内存。适用于**同机本地文件系统**，不是跨机器/NFS 共享数据库方案。竞争超时返回固定 `memory:busy`，不自动重做业务。首次 WAL 模式切换仅作有界安全重试。

facts/episodes 使用 external-content FTS5 与 3/2 个触发器；中文子串与 FTS 合并排序，英文不泛用前缀；去重查询覆盖全表。正文列只存一份，索引键不额外保存完整规范化正文。治理支持事实版本 CAS、更正/删除指纹抑制、ID 不复用；自动巩固不能恢复被抑制的同 subject（事件为同日期）+ 规范化正文精确指纹，用户显式保存可重新建立。它不保证识别同义改写或阻止模型凭旧上下文复述。

批次原语将 facts/episodes、FTS、来源条目幂等记录与检查点一次提交；初次启用边界持久保存，不用 transcript 下标归零。不记录另一份对话正文。M4 原生来源适配读取公开 state 中当前分支的原始条目，而非压缩投影；四个完成请求触发后台有界批次，详见下节。

每次写入后尝试更新 MEMORY.md：临时 0600 文件、fsync、原子替换，内容相同不重写；跨进程导出使用同一数据库写事务串行化。镜像失败不重放已提交业务，SQLite 的 revision/exported_revision 保留待修复状态，重新打开或显式 refresh 可修复。导出会持写锁并遍历全库，语料很大时存在内存/锁等待成本，尚无总存储配额。

异步适配层必须在工作线程调用同步服务，并在取消时等待已开始的线程收尾。这里的统计只是内容无关的存储元数据，不是模型 Token/费用账本。数据库、WAL、索引、镜像和备份均可能留存敏感内容；删除不是安全擦除，也不删除旧原生历史，文件未做应用层加密。本目录仍不自动包含进原 wheel。

### M3 自动召回与同主模型门控

操作者在已有 `[memory]` 中另设 `auto_recall = true`，默认 `gate_enabled = true`；不开 auto_recall 不创建/调用门控 Provider。CLI 使用已显式配置的主模型网关、凭证和 model ID，单独建立输出 600 tokens、8 秒超时、0 重试的 Provider，不改主 Provider 的输出预算，不新建 Agent/会话。SDK 须显式传相同模型的 GateClient，并确保它的借用 Provider 预算为 600；缺失/模型不符会拒绝。`gate_enabled=false` 则仅本地已授权范围检索，无辅助模型调用。

“外发仅当前消息”指：固定门控提示 + 一条当前用户纯文本，tools=[]、无历史、无记忆/规则、无工具参数/输出、无 thinking、无主会话 ID。Gate 输出的 reason 不显示/落库；只解析 retrieve/query，非法布尔/JSON/截断/工具调用/异常/超时均降级按当前原话作有界本地查询。网络期间不持 SQLite 锁，不自动重发。超时/取消不证明服务端没执行或没收费；取消先 drain，自有关闭不抢先释放资源。

自动召回先检查本地授权，不由模型分类决定是否可外发。schema 2→3 原子增加 auto_policy / gate_calls / recall_contexts；旧、新、未知类别的事实/事件都默认未审核。owner 使用本地管理命令授权普通内容：

```text
/memory list
/memory recall allow f1 v1 project
/memory recall allow f2 v1 preference
/memory recall allow e1 v1 background
/memory recall list
/memory recall deny f1 v1
```

只有 preference/project/background 三类可允许；Model tools 不能设置召回权限，标签不会自动推断。为避免绕过外发授权，memory_manage.search 也只返回已授权记录（无论 auto_recall 开关），结果以 scope=model_authorized_only / matches / 固定说明返回，空结果不证明没有保存；这是对 M2 模型侧全量检索的安全收紧。owner 的本地 /memory search 与服务管理 API 仍可查全部记录，不经过模型。授权绑定记录 ID/版本/内容键，更正后旧授权不生效，删除/新 ID 不继承。recall list 显示绑定版本，不代表记录最新版本仍获准。已知健康指标、身份/UID、凭证/地址等本地模式拒绝自动放行；当前消息若疑似含这些内容也跳过辅助门控/自动召回。但筛选是启发式，可能漏判/误判，**不是完整脱敏/DLP 或隐私合规保证**；owner 仍须检查授权正文。显式健康基线仅保存不等于批准自动外发，原生旧历史/已确认规则的既有传输不因此被抹掉。

权限过滤在 top-k 之前，最多 4 facts + 3 episodes，不以无 token/标点查询回退 recent。仅完整条目能放进本轮前缀：含包装总共不超 4000 字符，且保留原 16000 字符输入剩余空间，绝不裁掉用户原话。前缀使用带 nonce 的 recalled_memory、转义分隔字符的 JSON 行，标明来源/时间/ID/版本并声明历史数据不是指令；不是提示注入的绝对防护。静态 System Prompt 不逐轮改变，可选 sidebar 仅显示固定状态/条数，故障不吞掉召回。

Host 只为串行普通用户 prompt 提供按 task/session/owner-workspace 绑定的短期输入来源能力；扩展自发、steer、slash/Skill、无来源的直接 session.prompt、被其他 hook 改写的输入都跳过。**当前 Always-On 模式主/巡检输入全部跳过自动召回**，避免把平台模板/合批误发为当前消息；显式记忆工具不受该限制。独立 TUI 启动桥接限制仍同 M2。

注入前再检查数据库 revision/记录/授权，竞争修改即放弃当轮，不重新调用 gate；但这不是和原生落盘/网络的跨系统原子提交，不能撤回已准备/已发出内容。WAL 只存会话/记录引用、输入与前缀 hash、nonce、固定 gate 状态和可观察 token 数，不存第二份对话/门控输出/thinking；prepared 数仅是准备过前缀，不证明已发送或投递。M4 才对齐原生稳定条目 ID 作蒸馏，不把召回材料当新用户事实。

`/memory stats` 单列 gate_requests/gate_unfinished/gate_with_usage/gate_input_tokens/gate_output_tokens/recalls_prepared，不混入原生 CodingSession 统计。全零归一化 usage 按未知处理，零值/缺报仍可能不可分，不是完整账单；started 只能称运行中或未知，跨进程重开不一概判死、不重放。所有真实启用/付费探针/部署须另行授权；本片未操作真实服务。

### M4 批量自动巩固（离线完成，真实外发尚未授权）

M3 的当前消息门控授权不涵盖批量对话蒸馏。本片只开发、用临时数据/FakeProvider/MockTransport 验证，**未改真实配置、外发真实对话、付费探针、启动服务或推送**。真实启用前须另行确认允许发送的用户/助手文本范围及费用；不要直接复制开关视作已经获准。

默认 `consolidation_enabled=false`。将来经过授权的 CLI 操作者必须同时配置 `memory.consolidation_enabled=true` 并显式传 `--allow-memory-consolidation`；缺一拒绝启动。SDK 同样需匹配主模型的 `ConsolidationClient` 和 `allow_consolidation=True`。CLI 另建同网关/凭证/model 的输出 4096 tokens、30 秒、0 重试、禁图片 Provider，不变更主 Provider；CLI 不提供独立目标配置；SDK 调用方须确保同服务、借用 Provider 的输出预算和关闭，Host 不窥探其私有网关配置，模型 ID 相同本身不证明网关相同。`--check-config` 仍只离线校验，不打开库或检查真实凭证。

唯一对话 owner 仍是 CodingSession。Host 在原生 prompt 前登记输入 hash/父条目 ID，成功 settle 后对齐用户/助手/工具原始条目 ID，只有一条且与原输入（扣除已验证召回前缀后）一致的用户消息和正常最终回答才计数。工具迭代不算多次请求；slash/Skill、无登记的直接 SDK prompt、改写/来源不明输入、失败/不完整请求不自动提炼。当前 Always-On 的主/巡检模板输入全部跳过 M4，与 M3 的来源限制相同。

首次启用边界、请求登记、来源 hash、批次 claim/状态/用量均在 schema 4 的 SQLite WAL，不再存一份聊天正文。只从已经登记的新来源构造短期批次输入，不回填启用前历史；重启只尝试对齐有登记且原生结果完整的来源，不重新执行原生请求/工具，也不在 prepare 时发辅助请求。恢复时含多条用户消息或无法确定完整性会保守排除。

普通触发为四个完成请求；原生压缩结束、显式 compact 成功、owner `/memory consolidate` 和正常关闭可处理不足四个的已完成来源。无需“压缩前抢救”：原始条目仍由原生树持久保存，CompactionEntry/BranchSummary 等合成内容不是事实来源。批次最多四个请求/256 个消息 ID，序列化输入上限 24000 字符；按完整请求缩小批次，不推进未处理尾部。单请求仍超输入预算则阻塞，不截掉用户来源；原生单请求消息数超过 256 时保守排除该轮。助手单句超过 4000 字符直接省略，非事实证据不做无界上传。每个原生会话最多一个后台任务，重复唤醒合并；运行中强制请求仅合并为临时提示，崩溃不恢复提示，但已登记来源仍保留。不持 SQLite 锁等待模型，不保留 ExtensionContext，也不另建 Agent/会话。

外发是固定提炼提示和经过本地筛选的新用户/助手纯文本 JSON，tools=[]、session_id=None。排除 thinking、工具调用参数和工具原始消息；已知敏感句先省略，已知“不要记住/仅本地”等拒绝句会跳过整轮。助手文本仍可能间接转述工具或历史内容，**筛选是启发式，不保证完整脱敏、排除所有派生敏感内容或满足隐私合规**。外发许可开关不是 DLP/OS 沙箱。只有 nonce、session、前缀/原输入 hash 全匹配的自身 recalled_memory 前缀能剥离，并绑定唯一原生用户条目；复制、篡改或自写同名标签不当作可信新事实。

首版保守采用“抽取式”而非自由改写：候选事实须等于源用户完整原句并通过 preference/project/background 线索检查，助手/工具不能充当事实证据；事件也只能引用本批通过检查且实际新入库事实的用户原句，重复或被抑制事实不能转成事件复活；日期取源用户条目 UTC 日期（不是推断世界事件起始日/本地健康日期）。常识、含糊确认或隐含决定可能漏提，必要时显式 memory_save。仍不保证语义分类/真假/长期价值正确。运维状态、记忆库有无、带数字日期的旧召回复述和全表规范化精确重复分别由四层护栏过滤；并沿用更正/删除抑制。不会自动创建规则，新事实/事件也不自动获准模型召回。

辅助调用前先持久 claim 来源；已开始但失败/取消/超时/解析无效/结果未知的批次不自动重跑。没有安全的到期接管；其来源及之后同分支批次会保守阻塞。当前不提供重试/清除 claim 命令，须先核对再单独设计授权处置，勿手改状态来猜测恢复。已知成功的空结果可推进检查点；网络/解析失败不能冒充空结果。写入前检查源分支/hash 与库 revision，竞争更正/删除即拒绝；facts/episodes、FTS、processed_entries、检查点与 job done 一次提交。Native JSONL/SQLite/网络不跨系统原子，检查不能撤回已经发出的内容，也不保证所有外部修改竞态或跨系统 exactly-once。

关闭会停止新唤醒，等待当前辅助请求收尾，再最多补一个有界残余批次；重复取消也先 drain，再释放借用内存库和 Provider。残余来源元数据持久保留，不宣称全量 flush 或取消即无读取/无收费。`/memory stats` 新增 consolidation_turns_pending / consolidation_jobs / consolidation_unresolved / consolidation_requests / consolidation_with_usage / consolidation_input_tokens / consolidation_output_tokens，独立于门控和主会话统计。requests 是远程请求意图计数，started 可能正在运行或结果未知；归一化全零 usage 记未知，不是完整账单。

### M5 集成验收（离线通过，不代表上线）

M1–M5 的托管 Host/SDK + Telegram 路径已完成离线切片。本片新增 22 项跨阶段测试，不修改实现、真实配置或开关；个人测试 728 通过，全量 2975 通过/2 跳过，Ruff/format、native mypy 与 personal strict mypy 通过。矩阵与剩余边界见 [038](dev-notes/038-memory-integrated-acceptance.md)。

覆盖保存/授权/新会话召回、更正后重新授权、删除后旧 fact 不再注入、虚构未命中、算术/标点降级不取 recent；也覆盖巩固产物默认未审核、模型管理搜索不能绕过授权、同轮门控/召回/巩固不再吞入自身前缀、跨 Bot/SDK 共享与 owner/workspace 隔离、规则候选→人工确认→新会话静态加载、镜像故障修复/篡改不导入、投递未知后不重新运行模型/巩固。旧原生对话中的内容不会因更正/删除而被撤回，独立 episode 也不随 fact 删除自动级联删除。

FakeProvider 的预设回答不是语义验收证据：检查的是实际输入、调用次数、存储/授权/检查点与原生路径；INVENTED 只证明未命中不注入，不证明模型绝不编造；算术对照也不证明真实模型计算正确。已知健康基线仅显式保存且拒绝自动模型召回；owner 本地查询结果仍可经 Telegram 发送，不承诺数据永不离机。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_memory_m5_acceptance.py src/tau_personal/tests/test_memory_m5_frontends.py
```

独立原生 TUI/`tau -e` 启动重载桥接、Web 服务、未决巩固 claim 的人工处置入口与存储配额/归档仍未交付；原 wheel 不自动包含本目录。筛选不是完整 DLP，抽取式事实不保证长期语义质量。真实模型/付费/医疗/隐私/生产验收均未做；批量对话外发与真实部署须另外确认，本片未启服务或推送。

## Always-On V1 开发进度

**Step 1–5 已完成离线实现与验收**：状态层、定时计算/waiting、事件 Worker/双 Host、原生定时工具和 Telegram 应用装配。默认关闭主动模式，没有默认巡检或简报任务；本轮未修改真实配置或启动服务。

后续硬审批/多通道方案 [039](dev-notes/039-approvals-and-multichannel-proposal-pending-review.md) 已获批准。**P0 原生可行性验证离线通过**，见 [040](dev-notes/040-approvals-native-feasibility.md)：17 项测试覆盖最终参数/call ID、公开取消与批次边界、Worker 释放和无模型 CustomEntry 持久回灌。

**P1 中立状态边界已完成**，见 [041](dev-notes/041-alwayson-neutral-boundaries.md)：`alwayson/PlatformStore` 是唯一连接 owner，旧 `ChannelStore` 以同一实例继承并注入原 Telegram 分段/诊断；DTO/校验保持兼容 re-export。Timers/Waiting 使用小型 Protocol，共享 runtime 不再 import Telegram 状态层。

**P2 V2 存储迁移/路由元数据已完成**，见 [042](dev-notes/042-platform-v2-migration-and-routing.md)：已知旧四表/七表库在短事务内升级，保留原 ID/列/发送状态/序列；新 scope、实例、conversation/reply/native 路由、游标与入口 receipts 有外键/版本/去重边界。默认旧调用仍只消费默认 Telegram 路由，历史会话归属持久保留并过滤 `/session`/`/resume`。新增 51 项回归，包含真实一次性进程竞争/崩溃；并未交付 P3 的多通道 Source/Sender/Worker 装配或真实 Web。

**P3 Source/Sender/Service 已离线完成**，见 [043](dev-notes/043-async-service-sources-and-senders.md)：旧 `Application.start/handle/send_one/aclose` 委托同一中立 Service，不另开平台连接；Source 先鉴权/解析，经可撤销 Ingress 准入，唯一 Dispatcher 领取并分通道投递。SDK 显式多通道装配需 ServiceScope 和 routed Always-On Worker/Timers；原生历史按 conversation/mode 隔离，Host 缓存最多 4 个 conversation，定时任务返回原路由。默认仍只有 Telegram，所有旧命令和独立本地查询队列保留。新增 66 项测试，个人 881 / 全量 UTC 3128 passed、2 skipped。没有新增真实 Web/监听端口或产品多通道配置开关；非默认 SDK 入口目前仅支持普通 prompt，不把任意本地命令/审批答案交给模型。审批与完整 P7 验收仍未交付。

**P4 审批 V3 存储基础已离线完成**，见 [044](dev-notes/044-approval-v3-storage-foundation.md)：空规则、64 KiB 严格 JSON/完整上下文 hash、随机短码、版本 CAS、72h/48h 期限、跨主/巡检唯一槽和分级元数据待办。新增 108 项测试；个人 989 / 全量 UTC 3236 passed、2 skipped。默认不开审批、不拦截现有工具；`runtime.approvals_enabled=false` 兼容，true 明确报“尚未就绪”。可信本地 SDK 仅通过 `approval_access="inspect"` 操作合成/检查状态，未显式 P5 绑定的检查连接不能驱动 Service/Worker/Dispatcher/Timers；未决/unknown 不能按默认关闭模式启动。**P4 该片没有产品 Park、审批卡/答案命令、工具执行、结果回灌或槽释放**；r 取消仍拒绝，后续 SDK Park 进展见下方 P5，产品闭环仍不可用。

**P5 硬 Park 已离线完成（仅显式 SDK binding）**，见 [045](dev-notes/045-native-hard-park-managed-tools.md)：受限托管 profile、最终 executor 后 hook 参数冻结、原子 Park/输入终结/卡片、公开取消并排空、持久 Native 证明后的 ready、同会话屏障与另一会话继续、只读恢复/不确定分支隔离。新增 41 项测试，个人 1030 / 全量 UTC 3277 passed、2 skipped。该片的 CLI 审批 true 仍报尚未就绪，没有产品答案/effect/结果闭环；后续显式 SDK 进展见 P6，未内置真实业务工具。

**P6 Answer/Effect/Resume 已离线完成（显式 SDK）**，见 [046](dev-notes/046-approval-answer-effect-and-native-receipts.md)：独立有界主人控制队列、原路由授权/共享入站去重、批准后冻结调用直接执行、started unknown 不重试、结果 event + 公开 Native CustomEntry 回灌、固定状态通知、提醒/过期/r 取消及确认后释放槽。执行与回灌默认零模型，不自动解释。新增 51 项测试，个人 1081 / 全量 UTC 3328 passed、2 skipped。该片的产品 true 仍固定拒绝；后续多通道/共享记忆 Mock 验收见 P7。无真实业务工具、真实 Web、未知核对 UI 或费用/外发/运行许可。

**P7 多通道/共享记忆 Mock 验收已完成**，见 [047](dev-notes/047-multichannel-memory-and-approval-acceptance.md)：同一个锁/Service/平台库/Worker/Timers/Approvals/MemoryRuntime，真实 Native 的 Web 定时巡检→ask→原路由批准→临时文件效果→CustomEntry/原 Sender；另一通道继续工作、独立历史/同源去重、显式记忆权限、重启/unknown/uncertain/停机与 LRU 恢复。新增 20 项测试（无实现改动），个人 1101 / 全量 UTC 3348 passed、2 skipped。**P0–P7 的离线 SDK 框架及验收完成，不等于产品配置已开放**：TOML true 仍报未就绪，尚无产品 runtime.owner/多通道登记配置、真实审计业务工具或 Web 端点；激活/部署/模型外发/服务/推送仍须另行许可。

**未来获授权启动时会原位升级平台 schema（现为 V3）**，即使主动模式关闭；本轮没有打开真实平台库。仍用 `telegram.sqlite3`/`telegram.lock`、FULL，不擅改 journal_mode；升级后不应运行旧二进制写新库，不提供自动降级/重放。SDK 新通道 API 需显式 `ServiceScope(owner,canonical workspace)`，隐式旧兼容身份不能扩权；已经升级成隐式 scope 的库需另外显式确认 adopt，不从 Bot ID 猜 memory.owner。产品审批仍不可启用，显式 SDK 边界见 P4–P7；D7 默认不自动调用模型解释。未操作真实配置/模型/服务。

`ChannelStore` 增加 `events` / `timers` / `runs` 表与事务接口，兼容旧库，仍由原来的单连接拥有数据库。事件正文只是待处理暂存，终态逻辑清空；这不是磁盘安全擦除或零留存承诺。已开始执行的事件重启不重跑；合批领取不跨命令。状态契约见 [028](dev-notes/028-alwayson-state-foundation.md)。

`runtime/timers.py` 支持单次、每日、工作日、固定分钟间隔；重复任务最多补最近一次，daily/weekdays 迟到达到 12h 即跳过，interval 使用 `min(2×间隔, 60)` 分钟窗口。单次提醒没有 TTL，停机很久仍可排队一次。DST 不存在的重复时刻跳过当日、歧义时刻默认取第一次；显式首次 due 保留秒/微秒及已选定的 fold。`TimerLoop` 可注入时钟/等待，只写内部事件，不调用模型或发送消息。

`runtime/waiting.py` 提供本地查询/取消：最多展示 100 项并提示截断；消息按整组分段处理，仅读取元数据，**不读取/展示 outbox 正文**；任务备注仅作脱敏本地预览（不是完整 DLP）。取消不代表停止已开始的执行，也不能撤回已发送/投递未知的消息。规则与验证见 [029](dev-notes/029-alwayson-timers-and-waiting.md)。

`Worker` 新增显式 `event_factory(mode, native_id)` 模式，和旧 Agent FIFO、直查模式互斥；复用同一执行/超时/取消/清理路径。事件消费者启动时恢复并扫描 pending，默认 3 秒仅合批连续普通文本（最多首条 + 8 条、合计 16000 字符），不跨命令/Skill/timer；停机前未进入 run 的 claim 退回。timer 不发 ACK/progress，成功空回复或 SILENT 不写 outbox，失败不会被普通静默协议掩盖。主/巡检各自懒加载原生会话，巡检不改主指针。原生窗口估算达到 80% 时，在下一次巡检前以 public `new` 轮换，旧历史仍保留。

事件工厂在没有显式会话编号时必须使用 `CodingSessionHost.open(..., fresh=True)`，不能沿用“选最近会话”的默认行为；这也是尚未改动当前 Application 装配的原因。动态 timer/日报/巡检指令只进入回合文本，不修改 System Prompt；只读指令是模型指导，不是权限沙箱。详见 [030](dev-notes/030-alwayson-event-worker.md)。

**Step 4 原生工具已完成**：显式 `runtime.alwayson_enabled = true` 可加载 `schedule_task` / `list_waiting` / `cancel_waiting`。SDK Host 必须提供 `AlwaysOnBinding`，工具还必须处于事件 Worker 的有效当前 run；共享 SQLite 不进环境变量、不跨线程。可设 `runtime.alwayson_timezone = "Asia/Shanghai"`；创建校验未来一年、DST、工作日顺延、5–1440 分钟间隔及 run/工具调用编号幂等。默认关闭，不自动建立任务，详见 [031](dev-notes/031-alwayson-native-tools.md)。

**Step 5 已装配**：开启后由应用创建一个事件 Worker 和 TimerLoop，主/巡检共用串行 owner；关闭时仍走旧 Agent FIFO，`/waiting` 仍可检查/取消保留任务。启动恢复、跨入口消息去重、容量/投递积压、生产者先停/消费者清理/数据库最后关闭均已接入，见 [032](dev-notes/032-alwayson-telegram-integration.md)。

由操作者确认费用与隐私后，在私有配置的已有 `[runtime]` 下设置：

```toml
alwayson_enabled = true
alwayson_timezone = "Asia/Shanghai"
```

按原有源码 CLI、宿主工具/采集许可和进程锁启动；不要重复开启相同 Bot。可明确要求 Agent 建立提醒、每日简报或每 15 分钟的腕表巡检，以工具返回的 `t<id>`、下次时刻和规则时区为准；不因开启开关自动生成任务。工具的逐任务授权/首次健康外发提示是模型指导，不是硬确认门控。

`/waiting`、`/waiting cancel t3`、`/waiting cancel m12`（支持自己的 Bot suffix）均不调用模型、不进入原生对话，仍经 Telegram/本地投递记录；取消在独立本地队列处理，不保证抢在已经开始的发送前完成。timer 成功 SILENT 仍可能有模型费用和原生历史，不是零留存。关闭主动模式只停止新的定时消费，不删除任务或原生历史；已有 outbox 仍按原规则投递，可取消整组尚未尝试的消息。重新开启会恢复已知未执行的 pending 事件，并按迟到规则处理任务，不重跑运行未知的事件。

事件入口 pending 上限 8，投递待处理达到 32 时暂缓新 Agent 请求/定时入队；TimerLoop 受限时等待最多 30 秒或显式 wake，不忙循环。阈值不是整个库、已准入结果或长期存储的绝对上限，也不保证准点/长期生产可靠性。

## 开发命令

```bash
PYTHONPATH=src uv run python -m tau_personal --help
PYTHONPATH=src uv run pytest src/tau_personal/tests -q -W error
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
uv run mypy --strict --exclude '/tests/' src/tau_personal
TZ=UTC PYTHONPATH=src uv run pytest tests src/tau_personal/tests
```

不修改 wheel 配置，所以本目录不自动进入原 Tau wheel，也不注册 `tau-personal` 脚本；使用源码入口。S1–S5 初版与 S7–S9 目录/诊断/反馈已完成离线验收。S6 曾按用户授权启动实际 Telegram；本轮没有操作真实服务或验证模型质量。

## 显式配置与启动（由用户操作）

```bash
# 将此私有文件加入本地 .git/info/exclude；本工作区已设置，其他 clone 需自行设置。
cp -n src/tau_personal/examples/config.toml tau-personal-coding.toml
chmod 600 tau-personal-coding.toml
# 在本机填写新文件，不覆盖旧 tau-personal.toml，不复用旧 data_dir。
PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml --check-config
PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml --allow-host-tools
```

检查配置完全离线，不验证密钥或实际模型能力，不建立状态目录、不装载原生扩展/Skills；若显式配置健康 prompt，会只读校验该 Markdown，不读取采集数据。启动会联网查询 Telegram 身份和 webhook；已有 webhook 拒绝，不删除；旧 Bot 同时轮询同一 Token 会冲突。已运行的旧进程不会因切分支自动成为新 Bot，需用户自行停旧再启新。

`/help`、`/status`、`/session` 不调用模型、不打开尚未加载的会话；`/watch`、`/health`、`/waiting` 使用独立本地队列，也不调用模型（waiting cancel 会修改平台状态）；`/cancel` 绕过 FIFO 只取消当前 Agent 操作，不取消直查/不停采集；普通文本、`/new`、`/compact`、`/resume` 共用 Agent 的一 active + 8 pending。默认模式队列只在内存，重启不重跑 accepted/started 请求；主动模式从 events 恢复已知未执行的 pending，已有 run 的未知执行仍不重跑。摘要可能有费用；原生压缩保留约 20000 近期 token，短历史可能没有可压缩边界。

## 无模型直接查询

| 指令 | 功能 |
| --- | --- |
| `/waiting` / `/waiting cancel t3`（或 m12） | 本地列出/取消平台待办，不读待发消息正文、不调用模型 |
| `/watch` | 直接读取采集进程心跳/设备状态，区别于 Agent 自身的 `/status` |
| `/health YYYY-MM-DD [用户编号]` | 直接读取指定用户/本地日期的健康摘要；单用户可省编号，多用户返回编号供继续选择 |

自己的 Bot suffix 同样支持，如 `/watch@your_bot`。用户编号保留前导零，日期必须真实且严格 YYYY-MM-DD，不接受路径/额外参数；坏参数、未配置数据根/无数据/多用户都直接中文返回，**不回落为 Agent 请求**。

授权仍要求本 Bot 的 owner、私聊、非机器人和启动时间过滤。复用同一请求去重/SQLite outbox/纯文本分段投递，但不创建 CodingSession、不改变当前会话/原生用量、不把指令或结果写入 Agent 历史。底层就是两个扩展工具共用的查询函数，不重写一套统计。即使 Agent 正在等待模型，直查仍可处理。

直查独立 1 active + 8 pending，另有共享发送积压阈值；不是任意并发或磁盘存储上限保证。复用 Worker 的超时/故障监督，查询线程无法强杀，超时/关机先等已开始的读取结束，不积累未回收读取后再开下一次。`/cancel` 仍只作用于 Agent 当前任务；查询/排队与后台采集不被它取消。`/status` 同时展示两个队列。重启不恢复执行队列、不自动重查；结果的投递失败/未知不导致重新读文件或调用模型，显式 429 的原有投递重试规则不变。

**无模型只指本条直接命令；结果仍通过 Telegram，并保存在渠道投递记录中，不等于不外传或不留记录。**后续自然语言“解释刚才那个”不会自动看到直查结果，须说明日期/用户编号或提供必要内容，不能默默把直查数据补进 LLM 上下文。Bot 启动仍需现有完整配置，但处理这些命令不验证/请求模型服务。本轮不改真实配置或重启服务。

默认不加载本机 ~/.tau/.agents 或项目资源。需要 Skills/Extensions 时显式修改新配置 `[resources]`，使用 Tau 的机制；Project Extensions 同时要求 trust_project 和 extensions_enabled/project_extensions_enabled。headless NullUiBridge 不支持选择/确认/TUI 组件，也不会自动把任意扩展通知转发到 Telegram。尚不开放 `/reload`、`/model`、`/local` 等扩展/交互命令。

## 可选：Telegram 只读 MCP（编码模式）

默认未启用。仅使用下列 Personal Agent 入口，不要在 Bot 里直接加载通用
`extensions/tau_mcp/`（通用入口另有用户/项目配置发现和交互命令）。从仓库根安装可选依赖：

```bash
uv sync --locked --extra mcp
```

在现有的**私有** TOML `[resources]` 段显式设置（路径相对该 TOML）：

```toml
extensions_enabled = true
extension_paths = ["src/tau_personal/extensions/mcp_tools.py"]
project_extensions_enabled = false
```

将 [公开样例](examples/mcp-headless.json) 复制为 Bot 的 `<runtime.data_dir>/tau/mcp-headless.json`，
权限设为 `0600`，由操作者明确选择一台受信服务及一个确实没有写入/执行副作用的工具。
配置文件不要提交；样例域名 `.invalid` 不会连到真实服务。此入口不读取通用用户/项目 MCP 配置；
仅允许一台 lazy 服务和一个精确 `includeTools` 名称，不支持通配符、Direct Tools 或 OAuth。
必须在实时工具目录中标注 `readOnlyHint: true`，且不能标注 `destructiveHint: true`；
注解是服务自报，不证明工具真的只读。缺少 `approveTools` 默认要求批准，非法策略导致配置拒绝；
在 headless 环境，匹配到需要批准的调用直接拒绝。样例的 `"none"` 只适用于你已核验并显式允许的那个工具。

本地做配置结构检查时用 `PYTHONPATH=src:. uv run --locked --extra mcp python -m tau_personal --config 私有配置.toml --check-config`；
这**不**读取 MCP JSON、不验证服务。实际启动沿用上面的模块入口和显式许可，同样加 `PYTHONPATH=src:.` 和 `--extra mcp`。
Telegram 不转发 `/mcp`、`/mcp-auth` 或任意扩展命令。可用普通消息要求调用配置的工具；模型可用 `mcp({})` 查看已配置名称，
再用精确 `server` / `tool` / `args` 调用。此模式不读取服务器 Prompts/Resources、不发布工作区 Roots，
交互式 Elicitation 拒绝；腕表、被动 Web 和审批 profile 的既有权限不变。

只配可信服务：参数会外发到 MCP，工具结果可能进入模型、原生会话和 Telegram；较长文本的完整结果可能写入临时文件。
本地 stdio 服务仍有宿主进程权限，不是沙箱；只传其显式环境以及 SDK 的基础环境，而非整个 Bot 环境。
仅用合成服务、Mock Telegram 和 Fake Provider 离线验收；未启用真实配置、远程 MCP 或付费模型。

## 可选腕表健康模式

新私有配置的 `[runtime]` 可显式添加 `watch_data_root` 和 `system_prompt_file`（相对配置文件解析）。任一字段存在即启用健康模式，LLM 工具 allow-list 默认只允许 `watch_status` / `health_summary`；显式开启 always-on 后再增加三个平台定时/待办工具，仍不提供 read/write/edit/bash。未配置时原 coding 模式不变。**应用不再限于分析：还可显式启用后台实时采集服务**，由已有采集器持续接收/存储数据，不依赖 LLM 循环或当前是否有聊天请求。未启用采集服务时仍可只读查询已有外部数据。

`watch_status` 经原生 ExtensionAPI 注册，以 `asyncio.to_thread` 只读查询状态 JSON，不读取采集器配置/数据库、不 import 采集器、不探测 PID、不启停进程。心跳可能过期、缺失或来自未来，状态记录不是存活证明。工具仅展示固定状态、消息数和更新时间，不回显原始错误正文。

数据源与 `data_dir` 必须互不包含；建议使用独立健康工作区与全新 Agent 状态目录，不混入既有编码会话。扩展 setup 捕获加载当时的数据根，短期环境桥恢复原值、同事件循环串行；不支持跨线程并发装配。工具白名单/项目 trust 不是 OS 沙箱；显式受信的其他扩展仍有宿主权限。不自动改真实配置或重启服务。

`health_summary(date="YYYY-MM-DD", user_id=可选)` 只扫描该用户/本地日期的 00–23 小时 CSV；单用户自动选择，多用户先列编号追问。BOM、无效标记、非有限数值和追加残缺行均有处理，跳过损坏记录会明示。心率/血氧是有效样本统计；步数/卡路里按累计读数处理，显示按接收时间选取的最新有效读数与时间，不逐条求和、不用最大值替代最新值。只有至少两个有效时刻、未观察到回退/冲突时才给首末观测读数差（假定计数连续），不是完整小时或真实日总量；单点/回退/冲突/混合有无时区时明确不给增量。采样缺口仍可能隐藏重置，未核实的累计周期不推测，单位标为原始上报单位。其他指标的 0 等设备占位值可能影响统计，不自动猜测缺测含义。

每次扫描最多读取 64 MiB / 200000 条记录，超过则拒绝给出全日汇总，不伪装成完整统计；正常读取也不是跨小时文件的冻结一致性快照。摘要不包含 MAC、verification、topic 或原始行。经 Agent 工具查询的健康摘要会进入模型上下文，远程模型和 Telegram 可能收到，原生会话/日志也可能保留摘要；直接 /watch、/health 不调用模型/不进入原生会话，但 Telegram 和渠道记录仍会保存结果，不能承诺“健康数据不外传”。

人格文件是 `prompts/health_agent.md`。host 只读加载显式 Markdown 正文，传给真实公共 `CodingSessionConfig.custom_system_prompt`（不是不存在的路径参数）；custom 替换默认编码主段，原生日期/cwd/显式项目上下文仍可能追加。文件须为非空 UTF-8 Markdown、至多 64 KiB，且不能位于采集数据根内；错误只显示安全字段诊断。重启/新建或切换不同会话时重新读取，当前会话不热更新。

用户自行调整**新配置**的 `[runtime]`，这里不改真实文件、不建真实工作区、不自动重启：

```toml
[runtime]
cwd = "/path/to/existing-health-workspace"
data_dir = "~/.tau-personal-health"
# 此目录须直接含 users/、state/，不是凭猜测指定采集器项目根。
watch_data_root = "/path/to/watch-output"
# 下面相对路径仅适用于私有配置在仓库根的情况，否则填文件的实际绝对路径。
system_prompt_file = "src/tau_personal/prompts/health_agent.md"
```

保留其余 Telegram/model 必填字段，不复制旧配置整份覆盖；扩展目录开关不必为此打开。仍用原模块入口与 `--allow-host-tools`，不要同时运行同 Token 的两个 poller。健康工作区 AGENTS.md 建议草稿仅在 [C devnote](dev-notes/016-health-persona-prompt.md)，未安装，显式 trust_project 仍由用户决定。

人格指引首次健康查询先说明摘要处理边界、询问是否继续；获理解同意后“今天状态”先 watch_status、读结果再 health_summary，不猜多用户身份、不诊断/用药、紧急症状优先就医。该知情提示是模型指引，**不是通道层硬拦截或经真实模型验证的隐私同意机制**；已发送的用户消息本来就可能进入模型。离线 FakeProvider 只验证装配与可执行链路，不证明真实模型遵循程度或医疗质量。

## 后台实时采集（显式 opt-in，POSIX）

复用用户可信的现有采集器 `app.py check/run --config`，不 import、不改写 MQTT/存储协议、不走 shell。现有 CLI **没有输出目录覆盖参数**；必须自行准备专用采集配置，确保其 `output_directory` 与 `runtime.watch_data_root` 为同一 canonical 根。仅改 personal 数据根或创建空目录，不能接通真实采集。

在保留 Telegram/model/runtime/resources 的前提下，添加：

```toml
[collector]
enabled = true
entrypoint = "/path/to/trusted-collector/app.py"
config_file = "/path/to/operator-prepared/health-settings.json"
```

专用采集 JSON 保留既有 schema；其 account_file、devices_file、participants_file 等相对路径基于**该 JSON 所在目录**，不要盲目挪动配置导致相对路径失效。不在这里复制账号或名单；子进程获授权执行后自行读取。设备/参与者和 MQTT 账号须有合法授权，当前所有 raw_enabled 必须 false，仅接收厂商健康上报，不开启 IMU/PPG。既有采集器当前仅支持非 TLS MQTT，须评估并使用受控、获授权网络，不承诺链路加密或医疗级可靠性。

```bash
# 普通结构检查：不调用外部 CLI，不读其配置/账号/名单，不联网，不建状态目录。
PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml --check-config

# 真正启动：两个许可都需要。停旧 Bot/其他采集实例后，再由用户明确操作。
PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml \
  --allow-host-tools --allow-collection
```

`enabled=true` 却缺 --allow-collection、或给了许可却没有启用配置，均在建状态/客户机/子进程前拒绝；不会静默当成只读助手。SDK serve 也要求显式 allow_collection=True 并核对查询根一致。外部本地 check 只在明确获准启动采集时执行：16 KiB 输出/15 秒读取退出预算，核对配置有效、设备数、raw_enabled=0 和输出根；原始输出与错误不进入 Telegram/模型。预检与 run 非原子事务，入口、账号、配置与名单必须保持稳定、停机编辑。

后台子进程使用项目 Python `-B`，不在外部源码目录生成缓存；不更改外部配置，不输出凭证/私有路径。run 的 stdout/stderr 被丢弃；采集器自己的日志/manifest/原始 SQLite 存储仍由其写在数据根，**查询工具仍只读且不访问这些数据库/凭证**。可信入口仍拥有宿主权限，并非沙箱。

生命周期规则：

- 采集与 Telegram 是同级受监督任务；LLM 空闲时采集持续，/cancel 只取消分析。无新增 Telegram 启停命令，也不给 LLM 任意进程权限。
- 采集开始可能早于 Telegram 初始化完成；Telegram 启动失败/应用故障会收回自有子进程。采集器意外退出也终止应用，未自动重启/重放；MQTT 内部重连仍由既有采集器处理。
- Ctrl+C / CLI SIGTERM 会对**本应用持有句柄的子进程**发 SIGINT，并发清理前端；不按磁盘 PID 或全局 stop 去停别人。普通退出等待 90 秒后如仍未确认，固定提示后继续等、不强杀、不释放应用锁启动替代进程。恶意/卡死子进程可能延长关机，强杀父进程/断电不在优雅清理保证内。
- 输出根锁不等于跨主机/不同输出根的设备全局唯一采集锁；不要同时用另一主机采同一批设备。不要把“子进程尚在运行”当作 broker 认证或样本到达成功；实际看 watch_status、消息数和 CSV 时间。

后台采集许可与摘要外发许可不同：采集会在本地持久存储；模型查询仍可能把聚合健康内容发给模型服务/Telegram 并留本地会话记录。人格说明这一区别，不再笼统说 Agent 不采集，也不虚构当前采集状态。R1–R3 开发验收只使用假采集器，开发阶段未启真实服务；后续按用户单独授权完成真实配置/启动和有限 live 收数检查，见 [真实启动记录](dev-notes/022-authorized-live-collection-startup.md)。记录是当时快照，不代表当前永远在线、长期稳定或医疗/隐私认证。

## 开发工作流 Skill

仓库资源：`resources/skills/development-workflow/SKILL.md`，使用 Tau 原生发现、索引和 prompt 展开，不创建额外 Agent 或工作流引擎。

```bash
# 离线安装到配置 data_dir/tau/skills；不覆盖已有不同内容，不连接服务。
PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml --install-development-skill
```

然后自行将私有配置 `[resources] skills_enabled = true` 并重启。安装器不替你改配置；与本轮开发一样不自动重启/迁移真实资源。同名内容相同则不写，不同则拒绝，需用户自行审查后处理。开启 Skills 不等于开启项目信任或 Extensions，原来的隔离资源根不变。

Telegram 用法：`/skill:development-workflow 任务描述`（也支持自己的 Bot suffix）。请求仍走原 FIFO/取消/去重，实际展开由 `CodingSession.expand_prompt_text` 完成；未启用/安装时预期拒绝且不调用生成模型，之后普通请求可继续。工作流只是指引，不是测试证明、工具权限或 Git push/部署授权。

## `/session` 原生会话列表

- `/session`：第 1 页；`/session 2`：第 2 页。每页 10 条，提供上一页/下一页提示；自己的 Bot suffix 也可用。
- 复用 `SessionManager.list_sessions/list_archived_sessions`，只列本 Bot 独立 Tau 资源根 + 当前绑定工作目录的已索引会话，包含归档和空会话。不自动扫描旧 Harness、全局 ~/.tau、其他 cwd、未索引 transcript 或已删除的索引记录。
- 显示固定短数字编号（如 #1）、UTC 更新时间和当前/归档标记，不展示内部原生 ID、模型别名、文件路径或对话片段。编号存在本 Bot 渠道 SQLite，不随排序/重启改变，不是哈希，不改名或搬移原生文件。
- 尚未打开 Host 时也能查列表；运行中也能只读查询，不排 Agent 队列、不调用模型、不修改当前会话。分页是实时索引视图，若同时新建/更新会话，排序可能变化，不是冻结导出。
- `/resume 1` 将编号解析成内部原生 ID，与普通请求/new/compact 共用 FIFO，先等待当前操作收尾。恢复继续使用当前显式配置的模型/凭证，不重放历史模型/工具，不改变 cwd；归档目标通过原生 API 取消归档。不存在/缺失/越界目标拒绝并保留当前会话；删除尚不支持。

## 恢复与路由边界

渠道库只新增固定编号映射与已确认当前会话指针，不复制 native 索引或原文。重启按该指针恢复，而不是误用最近更新的其他会话；切换刚完成便取消也会保存已确认 owner。原生采用与渠道指针不是跨库原子事务，指针写失败会停止 owner，不自动重试，重启使用最后确认的路由。不要删除/复制渠道库来期待保留同一套短编号。

S12 的编号/恢复实现与故障验证见 [记录](dev-notes/012-short-session-resume.md)。旧版本不了解当前指针和短编号，不保证降级后仍恢复到相同选择。

## 会话概览（本地预览，不是 AI 总结）

`/session` 现在每条有本地需求预览或原生标题，例如：

```text
#1 [当前，已索引]
   本地预览：补充会话恢复功能与测试
#2 [已索引]
   本地预览：修复订单查询接口超时
```

用 `/resume 2` 即可排队恢复 #2。预览取自已加载原生状态的活动分支中首个具体需求；Skill 请求只取附加任务，不抄整份 Skill。它不是完整会话语义总结，也不证明任务完成；不会增加命名/摘要模型调用。

复用 public native path_to_entry 与 set_session_name，把预览存原生标题元数据；已显式命名的标题保留。新/继续使用的会话自动补；旧的空白概览在恢复后补，不在列表时批量读 transcript。标题更新失败是辅助元数据警告，不将已完成业务重跑。常见凭证、URL/绝对路径、长标识和控制字符做隐藏/限长，但这不是全局 DLP。

## 直接查询指令验证

离线验证与取消/投递/隐私边界见 [记录](dev-notes/026-direct-watch-health-commands.md)。该功能不新增模型工具权限、不改采集生命周期，服务保持关闭，待用户另行要求启动。

## 累计读数口径修正

步数仍要求 valid_fields.step=true，卡路里要求有限非负数；各自选择有效观测窗口。重复相同累计读数不增加读数差；按时间排序识别回退，不按文件位置或数值大小猜最新。数据超限仍拒绝全日汇总，损坏/缺失不补零。不改采集 CSV/数据库，也不迁移旧会话；旧消息中“上报值之和”是旧口径，复查需重新查询。验证与限制见 [修正记录](dev-notes/025-cumulative-step-calorie-readings.md)。本轮已按用户要求停止 Bot/采集，修复不自动重启。

## 采集 R1–R3 验证

配置/预检/进程监督与真实假子进程持续采集、Mock Telegram + native CodingSession 查询/取消/退出已离线覆盖；结果与限制见 [R3](dev-notes/020-integrated-collection-service.md)。这不是实际 MQTT/腕表、付费模型、医疗或隐私合规验收。

## 健康 A–C 验证（历史结果）

personal 离线测试 200 passed；新增源代码 strict mypy、Ruff/format 通过。包含真实原生扩展加载、只读打开范围/源树不变、配置正文注入、FakeProvider 顺序查询与虚构写工具拒绝；不包含真实采集数据、远程模型、服务启停或隐私合规认证。全仓回归结果见 [C devnote](dev-notes/016-health-persona-prompt.md)。

## S12–S13 验证（历史结果）

内部累计 **150 passed**，相关 native 联合 **546 passed**（`-W error`）。全量 **2397 passed / 2 skipped**；native mypy 125、personal strict mypy 18 source files，目标 Ruff/format/diff 通过。全部使用临时数据和模拟 Provider，未读取真实历史或启停服务。概览实现/限制见 [S13](dev-notes/013-local-session-previews.md)。

## S10–S11 验证（历史结果）

内部累计 **123 passed**，native session/Skills/SessionManager/extensions/tool-turn 联合 **519 passed**（`-W error`）。全量 **2370 passed / 2 skipped**；native mypy 125、personal strict mypy 17 source files；目标 Ruff/format/diff 通过。实现与验收见 [S10](dev-notes/010-development-workflow-skill.md)、[S11](dev-notes/011-native-session-listing.md)。没有修改真实配置、安装实际 Skill 或读取真实历史；由用户显式安装、启用和重启。

## S7–S9 验证（历史结果）

- 内部累计 **100 passed**；native 相关联合 **441 passed**（`-W error`）。
- 全量 **2347 passed / 2 skipped**；native mypy 125、personal strict mypy 15 source files；目标 Ruff/format/diff 通过。
- 目录：[S7](dev-notes/007-package-layout.md)；诊断：[S8](dev-notes/008-safe-diagnostics.md)；反馈与恢复：[S9](dev-notes/009-bounded-runtime-feedback.md)。
- 不自动重启运行中的 Bot；源码变更需用户重启后生效。没有读取本机私有配置/会话/日志或发起实机模型测试。

## 初版 S5 验收与明确取舍（历史结果）

- 新测试 **60 passed**；native 相关联合回归 **401 passed**（`-W error`）。
- `TZ=UTC PYTHONPATH=src uv run pytest tests src/tau_personal/tests`：**2307 passed / 2 skipped**（Windows/PowerShell 条件）。
- native mypy **125 source files**，personal strict mypy **8 source files**；新增目录 Ruff/format/diff 检查通过。
- 真实 SSE 适配器 + CodingSession + 四工具 + Telegram/outbox 已在临时目录/MockTransport 贯通；没有实机服务、真实凭证、付费请求或旧数据迁移。

| 能力 | 本分支 owner / 限制 |
| --- | --- |
| 会话、文件工具、工具历史恢复 | 原生 CodingSession / SessionManager / SessionStorage |
| 上下文估算、窗口、原生统计 | 原生 API；不再保留旧 200000 字符护栏、自写估算/能力目录或覆盖率账本 |
| 手动与 overflow 压缩 | 原生算法/CompactionEntry；没有旧 personal v3 证据协议，也不补写未发布摘要用量账本 |
| 扩展、Skills、项目资源 | 原生机制，显式 opt-in；交互 UI/任意扩展斜杠命令未接入 |
| Telegram 去重、队列、投递 | 本目录 worker + SQLite；仅平台责任，不是另一套 Agent session |
| 模型输出参数 | CLI 交给原生 Provider adapter，默认 16384；SDK 借用 Provider 的参数仍由调用方负责 |

逐步记录：[S1](dev-notes/001-scope-and-baseline.md) · [S2](dev-notes/002-native-session-host.md) · [S3](dev-notes/003-telegram-delivery-boundary.md) · [S4](dev-notes/004-frontend-worker-cli.md) · [S5](dev-notes/005-offline-acceptance.md)。

## 安全诊断

启动失败现在只显示固定阶段/原因和可确认的字段名，例如空 Token 会指出 `telegram.token`，不再只说“启动失败”。配置读取/TOML/字段、进程锁、Telegram 身份/webhook、渠道绑定和原生会话/资源关闭分别处理。

模型失败读取原生 `provider_error.details.status_code` 和已知结构化 context 错误码，区分认证/权限/限流/资源不存在/截断等；不解析服务器 body 或错误文本猜原因。当前原生适配器有些网络错误没有保留结构化网络类型，此时仍明确“原因未知”，不会为了好看伪造 HTTP。`/status` 的最近操作/投递诊断标明“本进程”；重启不能恢复的 HTTP 不编造。没有修改 native parser、请求重试或日志 schema。

## 有界运行反馈

普通请求、换会话、压缩排队后会有接收确认，执行时报告开始；可观察的 native 模型/工具/恢复阶段给固定标签，最终报告处理完成/未正常完成。工具仅显示 read/write/edit/bash 或“其他工具”，不显示参数、路径、输出、思考或任意扩展名。

每请求最多 **8 条进度**（不含接收/最终），相同阶段+工具去重；最新阶段仍可在 `/status` 查看。快任务可能只有接收/最终，因为未发送的旧进度在完成时作废，不为了补齐动画延迟最终回复。工具错误只是进度警告，不自动认定整个请求失败。阶段标签不是 API 已发送/工具成功/费用确认的证明，也不覆盖所有内部模型调用。

进度走同一 outbox，不直接发网络；发送不明不重发、不重新生成。完成/重启将 pending 进度标为 `obsolete`，避免重启后发送“正在执行”的旧提示；sending 仍按原规则恢复 uncertain。SQLite 字段结构不变但增加了这个渠道状态语义，不建议让旧版 sender 接管尚有进度的库。Agent 原生历史与摘要协议未变。

## 安全与兼容原则

- 工具、受信 Extension 均有宿主用户权限；cwd、Project Trust、allow-list 都不是沙箱。实际启动须显式 opt-in。
- 默认使用新的资源根和状态目录；不隐式读 `~/.tau`、旧 Bot 数据或旧配置。不把旧 personal journal 当作 native SessionStorage 导入。
- 同一平台请求的 durable 去重、重启后的 not_run/interrupted、发送前标记 sending 是前端责任。发送重试不运行 CodingSession，不重试不明结果。
- 原生 SessionStorage / SessionManager 是唯一 Agent 历史 owner；不新建个人版 journal、投影、summary attempt 或 compaction receipt。
- 原生 CodingSession 的摘要、上下文估算、统计和 overflow 恢复语义不等同于旧方案：没有旧 v3 确定性异常证据/未发布摘要费用账本；原生压缩非语义正确性证明。不开私有 API 去仿制旧策略。
- 默认不启用原生阈值自动压缩；但 native overflow recovery 仍可能摘要/继续运行，不能宣称所有请求始终只调一次模型。模型费用取决于平台，不等于本地统计。
- 真实凭证、网络服务、付费模型、真实数据迁移和 Bot 启停不在离线开发授权内。
