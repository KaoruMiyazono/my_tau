# 034 — M1：通道无关 SQLite 记忆存储与检索

## 计划与边界

批准基线为 `3945519`（033）。用户接受稳定条目 ID、原子批次、工具原文不外发、前端薄适配和删除防复活，并补充：owner + workspace 跨前端/进程共享，核心返回结构化数据，状态不能只留进程内存。

本片只做底座，不注册工具、hooks、命令或应用 TOML 开关，不读真实历史/健康数据/凭证，不建真实记忆库，不请求模型，不动 Always-On 或服务。第三项小模型仍是占位模板，未指定模型/服务和外发许可，不能擅自复用主模型或 Key。

## 实现结构

`src/tau_personal/memory/`：

- `config.py`：显式且默认关闭的 MemoryConfig；通道无关 MemoryScope；env_or 空白回退辅助函数（不会隐式载入配置）。
- `db.py`：线程安全单连接、WAL/FULL/3000ms busy timeout、原子建表、schema/范围验证、结构化固定失败码。
- `models.py`：不可变 Fact/Episode/Checkpoint/BatchResult/MemoryStats 和输入记录；正文、owner、路径不进 repr；不带 UI/网络协议。
- `search.py`：Unicode 词、仅 CJK 前缀、CJK 连续子串提取、参数化并集排序。
- `service.py`：FactStore Protocol、事实/事件治理、来源检查点/批次提交、镜像和内容无关统计。

核心没有 Telegram/TUI/HTTP/Provider 业务依赖，不创建 Agent、CodingSession、ExtensionRuntime 或另一套对话日志。原来的包级 Host 导出不变，新目录仍仅从源码使用，不自动进入 wheel/scripts。

## 范围与数据布局

共享根必须由各前端一致显式指定：

```text
<shared-root>/<sha256(JSON(owner, canonical-workspace-path))>/
  memory.db / memory.db-wal / memory.db-shm
  MEMORY.md
```

owner 是受信宿主映射的逻辑身份，不取 Bot ID/通道名；workspace 使用 expanduser/resolve 规范化路径。相同根和身份在不同服务实例/进程定位同一库，不同 owner/workspace 分库，库内绑定再次校验。移动 workspace 或改根不自动迁移旧库；Web 不能直接信任客户端提交的 owner/workspace。

新范围目录 0700，DB/镜像 0600；拒绝关键路径 symlink 和宽松的已有范围目录/DB 权限。不承诺对同一 OS 用户的恶意进程形成隔离或无 TOCTOU 的沙箱。

## schema / 事务

schema v1：

| 表 | 内容 |
| --- | --- |
| meta | schema 与 owner/workspace 绑定 |
| state | 全局数据 revision 与 exported_revision |
| facts / episodes | 正文、规范化内容 hash 索引键、来源、时间；facts 额外有版本 |
| facts_fts / episodes_fts | external-content FTS5；facts 3 个/episodes 2 个同步触发器 |
| consolidation_state | session_id、首次启用边界条目、末尾条目、检查点版本 |
| batches | 来源批次键、结果 hash、计数、提交版本，不存对话正文 |
| processed_entries | session/原生条目 ID/批次关系，重启和分支共享前缀去重 |
| suppressions | 被人工删除/更正内容的规范化精确指纹，不再保存被删正文 |

正文在基表只存一份，不增加完整小写正文列。去重覆盖全表：hash 索引定位后再次对实际正文 lower/strip 精确比较，包含 Unicode；hash 冲突不当作相同正文静默返回。AUTOINCREMENT 防止删除后的 ID 被新事实/事件复用。

commit_batch 接受已选好的稳定来源 ID、候选数据和 expected_revision / expected_checkpoint_version，一笔 BEGIN IMMEDIATE 提交数据、FTS、批次、条目处理记录与检查点。相同来源及相同结果重试只返回历史回执；相同来源结果不同、陈旧数据/检查点版本、来源重叠均拒绝，不自动重试模型或业务。同一批中间插入失败则全部回滚。

initialize_session 只首次保存启用边界，重新打开不归零或重设。这里不理解原生分支树，也不按 UUID 比较先后；M4 的 public session adapter 必须负责选取启用边界后的活动分支条目。尚未实现自动巩固任务的租约/调度或四轮触发，不能把原子提交原语当作完整自动记忆。

## 检索与治理

保留 `r"[^\W_]{2,}"`、lower、只对 CJK token 使用前缀。instr 独立提取 2 个以上连续 CJK 字符，所以 `Alex咖啡` 也能检索到“黑咖啡”里的“咖啡”。FTS 命中优先 BM25，其后仅子串命中按 ID 近因，事件增加日期近因。英文 build 不误匹配 builder。

搜索上限：4000 字符、32 个不同词或 CJK 子串、top_k/list 最多 200；超出明确 invalid，不偷偷丢弃查询后半段。空的手动 episode.search("") 可读 recent；非空但无有效 token 的标点/单字符算式不回退最近事件。后续自动检索不能把空 query 误当人工 recent。

事实显式更新/删除支持 expected_version；未知 ID 返回 False，无变化/重复不推进版本。后续适配器应传搜索返回的版本；不提供版本的兼容调用仍是显式最后写入语义。事件只删不改。

人工修改将旧值加入指纹抑制，删除也记录抑制。旧快照巩固受全局版本挡住；以后相同 subject（事件为日期）+ 规范化正文的自动候选仍受指纹挡住。用户显式保存可再次建立，且取得新 ID。不能声称会识别同义改写、解决模型推断错误，或删除已进入原生对话的旧事实。

## 跨进程与镜像

threading.Lock 仅保护当前连接；跨进程写入、版本 CAS、重复批次与镜像序列化都由 SQLite 管理。只支持同机本地文件系统，不用于 NFS/跨机器共享 WAL。

专项测试实际发现：多个进程首次切换 journal_mode=WAL 会立即 SQLITE_BUSY，即使设置 busy_timeout。修正为只对幂等的 WAL 初始化 PRAGMA 做最多约 3 秒的有界等待；普通写事务/原生工具/模型请求/未知执行都不自动重试。并发首次开库与写入复测通过。

每次写后尝试导出 MEMORY.md。导出持同一 DB 写事务，避免另一进程先写新镜像却被旧快照覆盖；0600 临时文件、fsync、replace、目录 fsync，内容相同不重写。文件与数据库不是跨系统原子提交：失败保留 exported_revision 落后，DB 业务不重做，重开/refresh 从数据库修复。镜像被外部改坏也可重建。

同步服务给异步前端使用时必须 to_thread 并在取消后 drain；M1 不新增后台任务或扩展上下文缓存。导出全库会消耗内存并持写锁，语料增大时需重新评估导出策略/配额，不保证每个并发写都不触及 busy timeout。

## 离线测试与审查

新增 50 项测试，全部临时合成数据：

- FactStore 全方法与运行时 Protocol、自监督检查、未知 ID、Unicode 全表去重超过 200 条、更新/删除触发器和 FTS integrity-check。
- 中文/混合查询、大小写布尔词、德文/俄文、CJK 并集排序、英文无前缀、无 token 查询和输入上限。
- owner/workspace 隔离、canonical 路径别名、同范围多实例共享、WAL/权限/symlink、未知 schema/缺 FTS5/建表失败回滚。
- 稳定启用边界与检查点、来源重叠/重启回执、空结果批次、部分写失败全回滚、更正/删除防复活、显式恢复。
- 镜像故障后业务已提交、dirty 持久化、重新打开修复、相同内容不改 mtime、安全错误码与 repr。
- 实际多进程首次开库、重复批次、竞争版本更新、合成子进程未 COMMIT 即退出后的 WAL/FTS 回滚；同连接多线程压力与 writer busy。

完整 diff 已检查，所有文件均在 src/tau_personal；未读取/暂存无关 dev-notes/bot-telegram-data-path.md。

验证命令：

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests/test_memory_storage.py src/tau_personal/tests/test_memory_concurrency.py src/tau_personal/tests/test_memory_integrity.py
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
uv run mypy
uv run mypy --strict --exclude '/tests/' src/tau_personal
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

最终结果：专项 50 passed；personal 551 passed；全量 2798 passed / 2 skipped（原 Windows/PowerShell 平台跳过）；原生 mypy 125 源文件、严格 personal mypy 42 源文件通过；Ruff/format 85 文件及 diff 检查通过。

首次全量回归同为 2798 passed / 2 skipped；完整审查后把超出 32 词/子串的搜索从截断改为明确拒绝，并加入同一参数校验测试，最终重新全量通过。最终日志为 `/tmp/my-tau-memory-m1-reviewed-utc.log`。这些是离线状态/检索契约验证，不证明真实模型语义、医疗准确性、隐私合规或长期生产稳定性。

## 下一片

M2：显式工具与前端薄适配、规则用户确认与持久化、原生命令及 Telegram 管理入口；核心接口仍不带 UI 文本或 channel ID。M3/M4 前小模型及外发范围需确认，不把占位模板当真实模型选择/隐私授权。所有真实配置、采集、Telegram/模型网络与部署仍需独立许可。
