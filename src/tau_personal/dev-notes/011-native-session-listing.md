# S11 — `/session` 只读分页列表，复用原生索引

## 开始前计划

Skill 完成后增加 Telegram `/session`，用户只要求列出，因此不擅自增加切换/删除。先明确范围：本 Bot 的独立 Tau home、当前绑定 cwd 的所有已索引会话（含归档），不是扫描全机/旧 Bot 历史。不读取原始对话，不触发模型。

## 实现

- runtime/session_listing.py 调用公开 SessionManager.list_sessions(cwd=...) / list_archived_sessions(cwd=...)。不新建 session catalog、JSONL parser、路由数据库或恢复协议。
- HostSettings.tau_paths 为 Host 和列表共用的原生路径配置，防止列表意外回落到 ~/.tau。列表不需要创建 CodingSession，也不创建 session 文件或修改索引。
- 每页 10 条，`/session [正整数页码]`，最多六位页码；越界有总数/页数提示。多页可浏览静态索引的全部条目，不依赖 Telegram 十段截断。
- 当前会话仅来自已打开 host 的 public session_id；未打开时明确说明。显示 UUID/UTC 更新时间/当前与归档状态，标题、model/cwd/path/消息摘要都不回显；原生自定义 ID 做固定掩码。
- owner/private/date/自己的 Bot suffix 先校验；列表在控制路径只读执行，不占 Agent FIFO，也不切换当前请求。请求通过已有 claim/finish/outbox 去重、投递。
- 查询异常只返回固定 Stage.STATE 诊断，不把坏索引内容/异常正文发出去，也不因只读查询失败强行中断正在执行的 Agent。

## 验证

新增 **16 项**，内部累计 **123 passed**（`-W error`）：

- 空列表不建 host/session；同一输入持久去重。
- 原生 prepare/index API 制造 23 条没有 transcript 的索引，三页覆盖全部条目，单页小于 3500 UTF-16；证明不靠打开原对话。
- 归档包含、其他 cwd 隔离、自定义 ID/标题/模型/路径不泄漏。
- 实际 native prompt/new 后列表含旧/当前 ID，查询不改变原生 entries 或增加 Provider 调用。
- 八种非法参数不进入模型或切换；运行中可读；权限/外部 suffix 在原生索引访问之前拒绝。
- 索引读取失败安全反馈、非有限时间处理。

native session/Skills/SessionManager/extensions/tool-turn + personal 联合 **519 passed**。UTC 全量 **2370 passed / 2 skipped**（原有 Windows/PowerShell 条件）；native mypy **125 source files**、personal strict mypy **17 source files**，目标 Ruff/format/diff 与文档/目录边界检查通过。

## 限制与 Git

列表基于可变原生索引，不是跨页冻结快照；用户同时新建/更新记录可能改变排序。未索引文件不扫描/导入，缺少或损坏索引不能靠本命令恢复。空但已索引的会话也计入；隐藏标题是有意的隐私取舍。

S10 `6f76f01`，本步单独本地提交。全部新增资源、代码、测试、示例和记录在 src/tau_personal；未推送新分支，未改 Tau 其他目录/pyproject。原有未跟踪 dev-notes/bot-telegram-data-path.md 保留未读/未纳入。没有读取实际配置/历史、付费调用、安装真实资源或启停 Bot，用户需显式安装 Skill、开启开关并重启后使用。
