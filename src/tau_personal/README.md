# Telegram frontend + Tau CodingSession

本分支 `personal-coding-session` 从最初 fork `3931dc8` 开始；旧 Harness 方案完整保存在个人 `origin/bot` 的 `fe107e2`。这里不是将旧实现改名后复制回来。

## 边界

```text
Telegram HTTP / authorization / durable delivery
  → bounded single-owner request queue
    → prepare_coding_session → CodingSession
      → native tools / sessions / context / compaction / extensions
```

所有新增实现、测试、示例和逐步 devnote 都在 `src/tau_personal/`。不改 `tau_ai`、`tau_agent`、`tau_coding`、根 tests、pyproject 或上游文档。用户目录、真实配置/凭证、旧 session 不属于代码迁移。

## 分步计划

1. **S1**：固定边界、启动/测试方式及验收清单。
2. **S2**：薄 CodingSession host；native prepare/adopt、工具、会话恢复、compact、非交互扩展、隔离资源根。
3. **S3**：仅渠道层的 Telegram HTTPS 客户端与 SQLite inbox/outbox。禁止不明效果自动重做。
4. **S4**：owner-only frontend、有界 FIFO、cancel/new/compact/status、显式配置与 CLI、进程锁。
5. **S5**：离线端到端和故障验收、完整回归、使用文档。

每步执行前说明目标，每步写 `dev-notes/NNN-*.md`，验证后独立本地提交。新分支不自动推送；用户明确要求的旧成果同步已经完成。

## 开发命令

```bash
PYTHONPATH=src uv run python -m tau_personal --help
PYTHONPATH=src uv run pytest src/tau_personal/tests -q -W error
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
uv run mypy --strict --exclude '/tests/' src/tau_personal
TZ=UTC uv run pytest
```

不修改 wheel 配置，所以本目录不自动进入原 Tau wheel，也不注册 `tau-personal` 脚本；使用源码入口。S1 尚无可启动 Bot，后续状态以各步 devnote 为准。

## 安全与兼容原则

- 工具、受信 Extension 均有宿主用户权限；cwd、Project Trust、allow-list 都不是沙箱。实际启动须显式 opt-in。
- 默认使用新的资源根和状态目录；不隐式读 `~/.tau`、旧 Bot 数据或旧配置。不把旧 personal journal 当作 native SessionStorage 导入。
- 同一平台请求的 durable 去重、重启后的 not_run/interrupted、发送前标记 sending 是前端责任。发送重试不运行 CodingSession，不重试不明结果。
- 原生 SessionStorage / SessionManager 是唯一 Agent 历史 owner；不新建个人版 journal、投影、summary attempt 或 compaction receipt。
- 原生 CodingSession 的摘要、上下文估算、统计和 overflow 恢复语义不等同于旧方案：没有旧 v3 确定性异常证据/未发布摘要费用账本；原生压缩非语义正确性证明。不开私有 API 去仿制旧策略。
- 默认不启用原生阈值自动压缩；但 native overflow recovery 仍可能摘要/继续运行，不能宣称所有请求始终只调一次模型。模型费用取决于平台，不等于本地统计。
- 真实凭证、网络服务、付费模型、真实数据迁移和 Bot 启停不在离线开发授权内。
