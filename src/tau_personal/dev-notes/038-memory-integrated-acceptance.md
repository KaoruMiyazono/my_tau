# 038 — M5：本地记忆跨阶段集成验收

## 结论与范围

基线 `4e11e19`，用户授权开始 M5。按先计划→最小验收测试→离线回归→完整 diff 审查→记录→独立本地提交执行。

**M1–M5 当前托管 CodingSessionHost/SDK + Telegram 记忆路径通过离线集成验收。** 这不是独立 TUI 插件/Web 发布、真实模型语义评测或生产上线。记忆、自动召回、自动巩固仍分别默认关闭；没有读取真实配置/凭证/历史/健康数据，没有外部模型/Telegram 请求、付费探针、服务启停、实际开关修改或推送。M3 门控许可不扩展为 M4 批量对话外发许可。

本片未发现需要修改实现的问题，只有两份新增验收测试、README 与方案状态/本记录，全部在 `src/tau_personal/`。Tau 核心、根 tests、pyproject、上游文档与外部采集器未改。无关未跟踪 `dev-notes/bot-telegram-data-path.md` 未读、未改、未暂存。

## 验收设计：观测输入与状态，不用预设回答冒充语义能力

只用合成事实、临时目录/SQLite、FakeProvider、MockTransport、真实 ExtensionRuntime/原生 CodingSession。复用公开 prepare/adopt/prompt/new、session.messages/state/stats 等与现有薄适配，不创建第二份 Agent/会话，不操作原生私有字段。

主模型返回固定占位回答；检查主 Provider **实际收到的消息**、辅助请求内容/次数、工具真实执行结果、授权/版本、来源检查点和持久状态。FakeProvider 的文字回答、门控选择和提炼输出都是人为设置，不能证明真实模型会作同样判断。

fresh-session 对照先让旧原生会话确实收到旧事实，然后关闭，修改记忆库，再用 `fresh=True` 建立新 session，确认不同 session ID、首轮前 messages 为空且 Provider 只有当前用户输入。旧投影仍能看到旧事实，明确更正/删除不会撤回已经进入旧历史的内容。

## 新增矩阵：22 项

### `tests/test_memory_m5_acceptance.py` — 16 项

| 场景 | 核对证据 |
| --- | --- |
| Recall | 已授权旧事实进入新会话回合前缀；gate 仅收到当前原话，未携带旧会话/记忆正文 |
| STALE：更正未重新授权 | 旧授权失效，旧/新 fact 均不注入 |
| STALE：更正后重新授权 | 同 ID 新版本进入前缀，旧正文不再进入新会话 |
| 删除 | 旧 fact 不再注入；旧原生历史仍保留它，不承诺磁盘安全擦除 |
| INVENTED | 合成不存在项目的 query 未命中、不注入任何记忆 |
| 算术 gate skip | 当前 `3+5` 不加记忆，不回退最近事件 |
| 算术 gate invalid | 无效 JSON 降级本地查询，无 token 时不取最近事件 |
| 标点 gate invalid | `!!!` 同样不回退最近事件 |
| M4→M3 | 四轮原生请求生成事实/事件；新条目默认未审核、不触发 gate，owner 授权后才注入新会话；真实 memory_manage.search 工具迭代仍只返回已授权记录 |
| owner 隔离 | 相同根/workspace、不同逻辑 owner 形成新库；在 gate 前发现无 eligible，辅助调用为零 |
| workspace 隔离 | 相同根/owner、不同 workspace 同上 |
| 镜像故障 | 注入导出失败后 facts/FTS 来源批次/检查点已经提交、job done 且 dirty；重开修复镜像，不重新调用提炼 Provider |
| 镜像篡改 | 修改 MEMORY.md/learned_rules.md 不导入新事实/规则；prepare 从 DB 修复，不把镜像中的伪造规则放进 system |
| 同轮 M3+M4 | 四轮都经过 gate/召回，M4 仍只计四请求；其用户输入等于原句，自身召回前缀/旧正文不回传为新用户材料，system 不动态变更；新条目不继承旧条目的召回许可 |
| CLI 离线校验 | 即使临时配置三个记忆开关均 true，--check-config 也不构造 Provider/创建 SQLite/共享记忆根 |
| Core 依赖边界 | AST 回归检查 memory/ 无 Provider/Agent/原生 UI/channel/runtime 导入；这是当前源码依赖检查，不是 OS 沙箱/形式证明 |

为防止“更正/删除后根本没调用门控”的假阳性，fresh-session 对照保留一条独立已授权 episode，所以更正/删除后 gate 仍执行，前缀也可能只包含该 episode。删除 fact 不等于级联删除所有相关 episode；这里只证明目标 fact 不再注入。

M4→M3 链路还核对主会话输入/输出为四次固定 usage 的 44/28，与 gate 的 3/2、一次 consolidation 请求元数据分开；辅助全零归一化 usage 仍记未知，不当成零成本或完整账单。

### `tests/test_memory_m5_frontends.py` — 6 项

| 场景 | 核对证据 |
| --- | --- |
| 两 Bot + SDK 共享 | 两个不同 Mock Bot/Telegram owner 映射、不同 data_dir 显式使用同一逻辑 owner/root/workspace：A 本地保存，B 本地查到并授权后召回，SDK 通过 workspace 符号链接同样命中；原生 session 各自独立，A 本地命令不打开 Host/调用模型 |
| 规则确认 | 原生工具只建候选，Telegram owner confirm 才提交；当前 system 不热变，新会话才静态载入，gate 不携带规则 |
| 显式合成健康基线 | 原生显式保存成功，owner 本地查询可见并留在 Mock Telegram/outbox；已知敏感召回 allow 拒绝，模型输入不带已存基线，不新增 coding tools |
| 投递未知后重启 | 原生四轮/M4 已完成，但 Mock 发送超时变 uncertain；重启收到同一 update 不重建 Host、不重跑原生模型/提炼，未知投递不自动重发 |
| 默认关闭 | Native/Telegram 不建记忆库、不注册记忆工具、辅助调用为零，Always-On 不被开启 |
| 提炼不写规则 | 恶意含 rules 字段的提炼 JSON 不能覆盖已确认规则/产生候选；批次不推进，保留未决状态，不自动重试 |

跨 Bot 的逻辑 owner 映射由可信测试配置明确提供，不说明任意 Telegram 用户可以分享数据库。未来 Web 同样不能直接信任请求体 owner。跨进程 WAL/claim/CAS/崩溃测试复用已有 M1–M4 套件并纳入全量复验；本片的多前端测试是同进程不同服务连接，不冒充新增分布式测试。

## 审查与复验

首轮两份测试 staged diff 共 750 行逐段审查，核对所有 I/O 都指向临时数据/MockTransport、无原生私有字段、清理顺序与断言证据。将健康用例名称改成“不是自动模型召回”，避免“stays local”误导：本地存储不等于 owner 的 Telegram 查询结果永不离机。随后补强 gate 输出用量、镜像修复后的 FTS 查询与检查点断言，复查增量/文档与最终 staged 范围，再重跑全量回归。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_memory_m5_acceptance.py src/tau_personal/tests/test_memory_m5_frontends.py
# 22 passed in 0.60s

PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
# 728 passed in 19.11s

TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
# 2975 passed, 2 skipped in 154.57s

uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 53 personal source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
# 111 files
git diff --check
git diff --cached --check
```

UTC 最终全量日志 `/tmp/my-tau-memory-m5-final-utc.log`；两项 skip 为原 Windows/PowerShell updater 测试。个人目录网络禁止 fixture 继续生效，未打开真实外部 socket。

## 已交付与未验收边界

已交付：渠道无关 WAL 服务、显式原生工具/本地管理、版本绑定召回授权、同模型 gate 窄适配、可核对用户原句的批量巩固、可信来源登记/检查点、受控关闭、薄 Telegram/SDK 共享、离线分片与集成验收。

保留的限制/未交付项：

- 独立原生 TUI/`tau -e` 启动/重载桥接、Web/Dashboard/HTTP 服务、单独发布包未提供；源码入口不等于原 wheel 自动包含。
- M4 是保守抽取式选择，不是自由改写摘要；隐含决定/背景会漏提，护栏也可能误判。Recall/STALE/INVENTED/算术仅验证通路和数据证据，不证明真实模型语义、准确回答、不会编造或医疗能力。
- 筛选不是完整 DLP；助手可能转述工具/历史，原生上下文/已确认静态规则/Telegram 有各自的外发与保留路径。删除不是安全擦除、撤回旧对话或语义防复活。
- M4 未知/失败 claim 不自动过期接管；人工核对/授权处置入口未提供，不能靠改 DB 猜重试。没有总存储配额/归档，镜像仍全库导出；不声称生产扩展性已验证。
- 当前 Always-On 主/巡检来源仍跳过自动召回/巩固。本片不改变主动开关、任务或暂停的部署决定。
- Scope/WAL 幂等不是 OS 授权/沙箱，也不是 SQLite/Native JSONL/Telegram/模型网络之间的分布式事务或工具 exactly-once。

因此 M1–M5 **离线开发切片结束**，不把它写成实际运行/隐私合规/收费或生产验收通过。下一步如需真实试用，仍须先单独确认启用项目、批量新用户/助手文本可外发范围、同模型服务与费用，再做有界的授权试用；本片不执行这些操作，也不推送。
