# 050 — 清理上游展示页与根目录资料

从本地 `personal-coding-session` 的 `b968d72` 切出 `personal-agent-cleanup`，在独立 worktree 开发。原工作区及其未跟踪文件不迁移、不修改。

- 删除上游官网、静态展示页、推送测试空文件及根 `plans/`、`examples/`、`docs/`、`dev-notes/` 的上游资料，以及 `TODO.md`、`CONTRIBUTING.md`。将 Always-On V1 设计和健康 Agent 交接稿移入本目录，修正本地链接。
- 移除仅依赖官网的 `tests/website/copy-code.test.mjs`、Python CI 之外的官网构建 job 和 Pages 部署 workflow。保留 Python CI 和 Python 包发布 workflow；不修改 GitHub 远端设置。
- `test_example_extensions.py` 和 `test_tool_turn_extensions.py` 改为加载包内原生示例；没有包内副本的 `permission_gate.py` 移入 `tests/fixtures/`。仅去除根副本和内置副本的文本一致性断言，保留真实扩展加载、工具行为和原生会话持久化覆盖。
- 不改 Tau 核心和内置包数据、Telegram runtime、腕表配置或功能；不接入新扩展，不读真实运行状态、不启停服务、不调用真实模型。

## 离线验证

- `TZ=UTC PYTHONPATH=src uv run --offline --locked pytest -q tests src/tau_personal/tests`：3359 passed，2 skipped（需要 Windows/PowerShell）；其中 personal 收集 1113 项。
- `uv run --offline --locked ruff check .`、`uv run --offline --locked ruff format --check .` 和 diff 检查通过。
- `uv run --offline --locked mypy`（125 个源文件）和 `PYTHONPATH=src uv run --offline --locked mypy --strict --exclude '/tests/' src/tau_personal`（81 个源文件）通过。
- 不排除测试的 `mypy --strict src/tau_personal`：58 个文件、2368 个既有错误；与原基线用同一 mypy 环境运行后，排序后的诊断完全一致。本片不改变 Personal Agent 测试的类型标注。
