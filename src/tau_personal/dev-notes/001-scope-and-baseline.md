# S1 — 新基线与职责边界

## 开始前计划

先存档旧成果，确认初始 fork，从该点新开分支；只建立新方案的职责/安全/测试约定，不立即生成一整套平台。

## 实际完成

旧 bot 快照 `fe107e2` 已推送并比对个人 origin/bot；包括原有注释、D1/Extension 学习指南及 integration-depth 复盘。新分支 `personal-coding-session` 基于 `3931dc8bd6c6e902d01bd954076cb4def2801625`，没有 reset、强推、历史重写或删除旧数据。

私有 TOML 原封不动；通过本地 `.git/info/exclude` 保持忽略，未把凭证写入新分支。此本地 Git 元数据不属于提交。原先 `learn/` 笔记在旧分支，并未被删除历史。

只新增本目录 README、AGENTS 与本 note。所有新增测试/devnote 也归本目录，避免为脚本入口/打包改 pyproject。

## 已追调用链

- `prepare_coding_session` → `PreparedCodingSession.adopt` → native storage commit。
- `CodingSession.load` → trust / resources / ExtensionRuntime / native tools / Harness。
- `CodingSession.prompt` 消费 native events，包含 input hooks、标题生成、自动压缩与 overflow recovery。
- `compact_detailed` 使用原生计划、摘要、CompactionEntry；不继承旧 personal v3 anomaly protocol。
- `SessionManager` 管理会话索引；显式 session title 可避免首次 prompt 的额外命名请求。

注意：静态注入 Provider 的配置 seam 与 native `new_session` 的 provider reload 语义不同，S2 必须通过测试确定适配方式，而非假设方法签名足够。

## 验收与限制

文档围栏/相对链接、diff 空白、基线目录边界检查；纯文档不声称重跑 pytest/mypy。后续必须同时执行内部新测试和根 native 回归；`TZ=UTC` 避免已知无关的 native TUI 日期假设。

当前不是已部署/已验收 Bot。新分支后续提交先仅保留本地，真实使用和上线另外授权。
