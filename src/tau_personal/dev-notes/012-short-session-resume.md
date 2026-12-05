# S12 — 固定短编号与 `/resume 编号`

## 开始前计划

用户要求不再展示冗长 ID，增加恢复命令，并补会话概览。本步先完成固定短编号/恢复；概览单独后续切片，不偷偷增加模型命名费用。仅在 personal 目录修改，不读真实配置或历史，不启停 Bot。

## 实现

- 渠道 SQLite 增加 session_numbers（原生 ID → AUTOINCREMENT 数字），以及 meta.current_session。它们只用于人类界面与前端路由，不复制原生会话索引、消息或摘要协议。
- 编号首次遇到后固定，不随时间排序、分页和重启改变；重复注册不消耗新号，删除后不复用。`/session` 改显示 #1/#2，内部 UUID/自定义 ID 均不再发到 Telegram。
- `/resume 1` 是普通 FIFO mutation，不绕过当前任务；own Bot suffix、权限、去重、取消和重启不重跑均沿原机制。
- 原生 resume() 对配置 Provider 可能重新解析凭证。继续使用已验证的 public prepare/adopt 静态 Provider seam，从 SessionManager 获取目标、由原生 SessionStorage 读取/修复历史；恢复始终使用当前显式模型与资源，不猜旧凭证、不偷偷切 cwd。
- 验证目标属于当前 cwd 且 transcript 在该 Bot 私有 Tau sessions 根；missing/未知/外部路径预期拒绝，不新建替代，不替换当前 owner。归档目标成功准备后使用 native unarchive_session。
- 成功 adopt 后关闭旧 session；取消若在采用后抵达，记录已确认 owner。路由指针写失败 fail closed，不以重新执行补偿；重启读最后确认的指针。原生采用/索引和渠道库不是分布式原子事务。
- 未打开 Host 的显式 resume 可直接准备目标，不先创建其他空会话；正常 lazy open 依已确认当前指针恢复。原生 title 不再强制改回 Telegram，仅未命名时保留非模型 fallback 以禁用额外命名调用。

## 验证

新增 **13 项**，内部累计 **136 passed**（`-W error`）：固定编号/不烧号不复用、实际 native resume/current/原文保留、重启前没再 prompt 也选对会话、归档恢复、非法参数、未知/缺失目标、FIFO+cancel、路由提交失败不重跑、foreign path 不读取。

旧分页/只读测试改为断言短编号，不降低页覆盖、权限、路径隐私、无模型调用和 metadata-only 条件。personal strict mypy **17 source files**、Ruff/format/diff 通过；全量 native 回归留待概览切片一起执行。

## 范围

新增渠道表/metadata 不迁移/改名 Agent 文件；旧渠道库可增量建立编号，首次分配顺序不是绝对时间编号。损坏索引/当前文件不靠删除数据或扫描旧日志自动修复。后续概览将明确为本地预览而非 AI 总结，并保留 native 标题 API。
