# 000 — 保存 Harness 方案，准备 CodingSession 新分支

## 本步计划

审查并保存当前 Harness 方案及已有中文注释、学习笔记；推送已确认的个人 `origin/bot`。核实最初 fork 基线，再从该基线创建独立新分支，不 reset/强推旧分支。

## 审查与边界

- 起点：`ae95195`；初始 fork 基线：`3931dc8bd6c6e902d01bd954076cb4def2801625`。
- 已阅读 Extension 学习指南及 integration-depth 复盘，并核对 CodingSessionConfig、prepare/adopt 的真实入口。
- 用户授权保存此前未提交的 Worker/Telegram 中文注释、D1/Extension 学习笔记、integration-depth 文档与索引；它们不应因切换分支而丢失。
- 此快照无业务执行逻辑改变。先前全量测试结果为 2774 passed / 2 skipped，不冒充本次重新运行。
- 私有 TOML、会话、凭证不入 Git。新旧方案使用不同状态根，不做会话格式迁移，不启停实际服务。

## 下一分支约束

新方案采用 Telegram frontend → 单 owner 调度 → CodingSession。CodingSession 负责原生 session、tools、compaction、resources/extensions；不再实现另一套 Agent journal / projection / summary protocol。

新增代码、测试、示例、README、逐步 devnote 全部放入 `src/tau_personal/`。保持 fork 基线的其余目录和 pyproject 不变，因此开发入口是 `PYTHONPATH=src uv run python -m tau_personal`，测试显式指定内部 tests 路径；不声称原 wheel 自动包含新增包。

## 本步验证

检查完整注释差异、读完新增笔记；检查文档围栏/本地相对链接、diff 空白及新增内容秘密特征。推送后单独比对远端 bot 的 commit。新分支尚不代表已实现或上线。
