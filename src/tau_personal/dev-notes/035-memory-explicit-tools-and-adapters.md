# 035 — M2：显式记忆工具、规则确认与原生/Telegram 薄适配

## 授权、计划与范围

用户要求“推送并开始 M2”。先核对当前分支/远端，普通非强制推送 `personal-coding-session` 到 origin：`cd6401f..ffe9f70`，包括批准方案与 M1；未推送其它分支、未重写历史。本片 M2 完成后独立本地提交，不把本次推送授权扩成自动推送后续成果。

计划：通道无关核心新增结构化治理、规则候选/确认/限额、持久幂等；同步原生 Extension/命令加 off-loop 数据库桥；复用 Telegram 独立本地队列；验证实际原生 Runtime、MockTransport、线程取消与 SQLite 多进程。只改 src/tau_personal，不改 Tau 核心/根配置/根 tests。

没有改真实私有 TOML、启停服务、读取真实历史/健康数据/凭证、请求真实模型或部署。小模型仍是模板占位，无服务/模型/外发授权，不复制主 Key，不做检索 gate/自动召回/自动巩固。

## 核心与 schema 2

- `memory/governance.py` 是事务内治理：显式保存、事实版本更新/删除、事件删除、规则候选/确认/取消。
- `Mutation` / `MutationResult` / `Rule` / `RuleProposal` 为冻结结构化记录；`MemoryService.rules()`/proposals()/stats() 不让 Web 解析 Telegram 文案或 Markdown。rules_text() 只是已确认规则的派生 Markdown 快照。
- schema 1→2 在同一写事务新增 rules、rule_proposals、mutations 并设置镜像 dirty；范围验证先于迁移，保留 M1 事实、FTS、启用边界和检查点。迁移失败全部回滚。
- 写操作可传持久 key：规范化 payload hash + 内容无关回执与业务一起提交。相同 key/相同操作回放历史回执，相同 key/不同操作拒绝；不会因为保存回执遗失、随后内容被删除，就在旧调用重试时重新保存。新 key 不等于语义意图去重。
- 事实更新/删除仍使用 M1 指纹抑制和版本 CAS；原有 FactStore 方法委托同一治理原语，不在前端复制业务 SQL。
- 统计增加规则数、待确认候选数、幂等操作数，无正文/owner/路径/Key；不是 Token/费用统计。

## 规则确认不是模型自行确认

memory_add_rule 仅生成待确认 p 编号；模型没有 confirm_rule 工具，传 confirmed=true 会拒绝。owner 在 `/memory rules` 核对后，亲自 `/memory confirm p编号`；也可 `/memory cancel p编号`。Telegram 走既有 owner/private/non-bot/time/suffix 授权，Native 命令来自受信会话前端。

候选正文/状态落 WAL；同一候选不可变，确认/取消清空候选正文，确认后规则正文在 rules 表。确认逻辑在 SQLite 写事务内，两个进程并发提出/确认同一幂等调用不会追加两条规则。单条最多 2000 字符，最多 128 个 pending，已确认规则含标题/换行总计不超过 8000 字符；不自动压缩或删除规则腾空间。到达上限需另行授权治理。

规则只逻辑追加，learned_rules.md 是数据库投影，不是权威状态：只包含已确认规则，原子替换并 fsync，可从 SQLite 修复，不自动导入手写旧规则。修改镜像不改变已确认规则。保存/确认不热改当前 System Prompt；只有新建/恢复等重新准备会话时加载静态快照。

这不是 OS 沙箱：拥有任意宿主代码权限的受信扩展/编码工具仍能访问文件。普通 memory_save/更新/删除的“须明确用户要求”是模型指导，不是通用自然语言意图证明；规则确认则确实不提供给模型工具调用路径。

## 原生 Extension 与异步桥

新增 `extensions/memory_tools.py`：同步 setup、同步 /memory handler、二参数 shutdown/tool_result hook，注册 memory_save / memory_manage / memory_add_rule，sequential 执行。健康模式额外白名单只有这三个记忆工具，不引入 bash/read/write/edit。

Native 工具调用以 session_id + tool_call_id 的 hash 生成幂等 key，generation/cwd/关闭状态检查后才执行。未知字段/非法类型/缺版本/事件更新均拒绝。工具输出及 tool_result hook 总文本最多 24000 字符，优先在最后 2000 字符窗口回退行边界；单行巨文不截空并明确提示缩窄查询。

实际核对发现 setup 时原生还没有附着 session_view，不能在 setup 调用 context.cwd。由受信 Host 在准备前验证 workspace，setup 只收显式绑定，每次工具/命令再查公开 context 的 cwd/session_id/generation；实际原生加载测试覆盖该时序。没有使用原生私有字段。

`runtime/memory_runtime.py` 只管理 MemoryService 的异步生命周期，不是第二个 Agent/Extension/history runtime。所有 SQLite/镜像操作在 to_thread 中完成；已开始线程受到 shield 并在取消时 drain，重复取消也不能提前关库或放下一个操作。初始化取消会清理刚打开的服务；close 复用受保护关闭任务，先等待正在执行的线程。

HostSettings.memory 为显式 MemoryConfig。SDK 独立 Host 拥有服务；Application 打开一个 MemoryRuntime，主/恢复/巡检 Host 借用它，新建/关闭旧会话不误关共享服务。启用与 alwayson 独立，默认 None/关闭。

同步 Native 命令不等线程/HTTP：只入本进程临时队列（最多 8 项），立即返回“尚未完成”，真正结果异步 UI notify；shutdown 撤销接收、取消/等待全部自有任务。这个临时执行队列不是持久业务状态，不宣称 crash 后恢复执行；规则/修改状态与回执仍在 SQLite。headless 没通知 UI 时不要只凭受理回执推断完成，应使用工具/本地命令查询。

加载要求明确 MemoryBinding；不扫描全局配置/环境或猜测 owner。**独立 tau -e/TUI 的启动与重载桥接尚未提供**；SDK 调用者须先校验目标 cwd，准备/加载时注入绑定并负责 runtime 生命周期。这里完成的是受管理 Host/SDK 中的真实原生 Extension，不声称已经发布独立 TUI 插件或 Web HTTP 服务。

## Telegram 薄适配与配置

新增可选 `[memory] enabled/root/owner`，workspace 取 runtime.cwd；缺必填、错误类型、根与工作区/腕表数据互相包含均拒绝。公开示例默认 false，普通 --check-config 不开库、不读规则/旧会话、无网络。owner 为显式通道无关逻辑身份，不能自动取 Bot ID。

`/memory list/search/stats/rules/save/delete/rule/confirm/cancel/consolidate` 使用现有 1 active + 8 pending 本地队列，不创建 Host、不改原生对话/路由/标题，不调用模型；输出依然经 Telegram/outbox 留存。事实删除必须 f编号 + v版本，事件 e编号无更新接口。不支持路径命令/任意扩展 slash。consolidate 明确返回“未配置小模型”，不是假的已巩固。

平台 requests 负责消息准入去重，执行中的本地命令生成一次 opaque mutation key；不自动从重启未知记录恢复执行。记忆库与平台库不是跨库原子事务，重启提示“可能已写库，先查询”；取消/超时也不谎称只读或没有写入。投递/队列积压阈值沿用既有边界；memory 不落入普通 Agent 事件/合批。

关闭：停生产者→drain 两个 Worker/所有 Native Host/命令任务→停 sender→关 memory→关平台库；没有服务管理或自动重启。健康人格补充可选显式记忆/模型与 Telegram 留存边界；/status 只报告开关与“无自动召回/巩固”，不读记忆正文。

## 镜像失败与持久状态

MEMORY.md 与 learned_rules.md 各自原子替换，不具有跨文件/SQLite 原子提交。业务提交不因镜像失败重放。新增“无事实变化但规则镜像被外部损坏/缺失”的 dirty 持久化修复；状态库不可写时不能保证故障标记本身成功。与 M1 一样，明文、索引、WAL、镜像、备份和旧原生/Telegram 历史可能保留内容，删除不是安全擦除。

## 离线验证与完整审查

M2 新增 38 项，记忆合计 88 项；覆盖：

- 修改幂等回放/同 key 冲突/旧保存回放不复活删除；CAS 更新/删除；回执无正文。
- 规则提出/确认/取消、重启跨实例、并发跨进程、不允许模型 confirmed 参数、上限与多行拒绝；仅确认规则进快照/镜像。
- schema 1 迁移、数据/检查点保留、迁移失败回滚；外部规则镜像故障 dirty 持久化与修复。
- 真实 ExtensionRuntime/Native Session 工具调用、静态 prompt 新会话才变、旧工具闭包失效、真实 tool_result 总预算；FakeProvider 只有预期主模型轮次，无额外请求。
- Telegram owner/suffix/非法参数/关闭配置不回退模型，独立查询无 Host/历史/会话路由，真实 Application/Native Host 借用同一服务、新会话不关闭服务、重启未知不重放。
- 开库取消清理、线程取消后仍可能提交、重复取消 close 等线程、不用取消冒充回滚；配置默认关闭/纯离线校验。

完整 diff 2246 行已分段审查，再补齐结构化 Rule 读取接口与参数类型校验后重新全量验证。所有代码/文档/测试均在 src/tau_personal；未读取/修改/暂存无关 dev-notes/bot-telegram-data-path.md。

最终：personal **589 passed**；全量 **2836 passed / 2 skipped**（原 Windows/PowerShell 跳过）；原生 mypy 125 源文件、严格 personal mypy 46 源文件，Ruff/format 92 文件、diff check 均通过。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
uv run mypy
uv run mypy --strict --exclude '/tests/' src/tau_personal
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

最终回归日志 `/tmp/my-tau-memory-m2-reviewed-utc.log`。只证明离线契约与生命周期，不证明真实模型服从、医学/语义准确性、隐私合规、生产稳定性或分布式 exactly-once。

下一片 M3 为门控召回；真实启用前仍需用户指定小模型服务/模型及允许外发文本范围，不能把先前占位模板视为授权。
