# my_tau Agent Instructions

## 项目定位

`my_tau` 是基于 Tau 的个人二次开发与学习项目，也是用于实习求职展示的工程作品。目标不是复制 Akashic，也不是把 Tau 改造成另一个完整平台；应在理解 Tau 当前架构的基础上，逐步做出有明确用户价值、可验证、能在面试中解释清楚的改进。

- Tau 上游项目：<https://github.com/huggingface/tau>
- 上游路线图可作参考，但本仓库的明确需求和用户指令优先。
- **Akashic 是学习参考，不是本项目的规格、依赖或架构模板。**借鉴一个设计前，先说明它解决的问题、Tau 是否也有这个问题、Tau 现有边界能否更简单地解决。

## 工作原则

1. **先理解，再改动。**先读本文件、`README.md`、相关 `CONTRIBUTING.md` 内容，再沿实际源码调用链和测试确认现状。不要只根据目录名、旧笔记或 AI 总结推断行为。
2. **小步 Vibe Coding。**把需求拆成一个可以验证的小切片：明确目标和验收条件 → 定位实现与测试 → 简述方案/风险 → 做最小改动 → 跑定向验证 → 检查完整 diff。避免一次生成大规模重构，再靠“看起来合理”判断完成。
3. **模型输出是草稿，不是证据。**检查生成代码的调用方、数据流、异常和取消路径；核对依赖 API；不编造测试结果、性能数字或功能状态。
4. **保留原有工作。**开始前检查 `git status` 和目标文件的本地改动。不要覆盖、丢弃、格式化或顺手修复与任务无关的本地修改；发现基线测试失败时先区分既有失败和本次回归。
5. **不过度设计。**优先使用 Tau 已有抽象。只有出现可复现的需求、重复逻辑或明确边界问题时才新增框架、服务层、插件层或配置机制。
6. **重要决策可解释。**实质性功能应能说明：解决什么问题、为何放在这一层、考虑过哪些替代方案、有哪些限制、怎样验证。为较大的架构改动补充 `dev-notes/`；用户可见行为同步更新 `website/content/` 或 README。

## Tau 架构边界

当前代码按三层组织：

```text
tau_ai      Provider 与模型流适配
    ↓
tau_agent   provider-neutral 消息、工具、事件、Agent loop、Harness
    ↓
tau_coding  CLI/TUI、CodingSession、资源、持久化、项目上下文与 Extensions
```

关键区分：`AgentHarness` 是可复用的 Agent 引擎；`CodingSession` 提供 coding-agent 环境；TUI 是一种前端。

- Provider 差异尽量收敛在 `tau_ai`；Agent loop、消息和工具协议放在 `tau_agent`；CLI、TUI、路径配置和 coding 应用策略放在 `tau_coding`。
- 保持 `tau_agent` 不依赖 Textual、Rich、Tau 文件路径、CLI 或 coding 专属资源。跨层通信优先使用已有类型化消息/事件/API，不反向导入高层实现。
- 前端消费 provider-neutral 事件，不直接依赖 Provider 原始流块；不要把渲染状态当成 Agent 或 Session 持久化状态。
- 明确区分模型上下文、内存中的消息、Session entry 和 UI 展示。压缩上下文不等于删除 append-only 会话记录；工具调用、结果和错误也有不同生命周期。
- 工具 JSON Schema 是发给 Provider/模型的描述，不自动代表 Tau 已校验执行参数。Executor 必须验证参数、权限、错误和取消。
- 修改 Extension 时优先使用 Tau 的 `setup(tau)`、`ExtensionRuntime` 和公开 API；不要未经需求就在 Tau 中引入 Akashic 的 `ServiceKey`/Fiber/Effect 组合内核。

## 如何借鉴 Akashic

可以重点学习 Akashic 的工程方法，而不是照搬它的实现：

- 关注清楚的模块 owner、类型化契约、生命周期/取消、持久化边界和失败恢复；
- 把这些思路翻译为 Tau 当前的 Agent event、Session storage、工具和 Extension API；
- 对照 Tau 的体量和目标，选最小可用设计；不为“以后可能扩展”先建一套通用插件平台；
- 不复制 Akashic 的产品假设、配置协议、数据库/账本、部署形态、命名、插件 API 或大段源码；不让 `my_tau` 直接依赖 Akashic；
- 参考 Akashic 的方案时，在设计说明中写清“借鉴的原则”和“没有照搬的部分”，避免把另一个项目的惯例误当成 Tau 的约束。

## Vibe Coding 建议流程

个人 Bot 下一阶段的补充准则与切片顺序见 [`dev-notes/bot-next-vibe-coding-policy.md`](dev-notes/bot-next-vibe-coding-policy.md)，职责目录见 [`dev-notes/bot-code-layout.md`](dev-notes/bot-code-layout.md)。两者不替代本文件、不授权自动实现整条路线图；参考 Akashic 时仍保留本项目的测试与安全约定。

### 1. 把想法变成可验收的切片

开始写代码前，用几句话回答：用户痛点是什么？当前行为是什么？期望行为是什么？哪些行为明确不变？最小验收条件是什么？若需求涉及架构边界、数据迁移、凭证或破坏性行为，先确认决策，不要让模型自行补产品需求。

### 2. 追一条真实调用链

从入口、调用方和消费者入手，配合相关测试确认改动落点。优先使用 `rg`、测试名、类型定义和事件/entry 流向；读较大文件时按职责拆分，不把“全文件读一遍”当成理解架构。

### 3. 先写最小设计和反例

列出要修改的文件、公开 API 是否变化、持久化/恢复/取消是否受影响，以及一个成功场景和至少一个失败/边界场景。无法确认的协议或行为先标出问题，不擅自发明兼容规则。

### 4. 分块实现并及时验证

先写或调整能描述行为的测试，再实现最小改动；每完成一个切片就跑定向测试。外部 Provider、网络、时钟和长任务优先用 FakeProvider、fake 工具或可控 fixture，避免普通测试依赖真实账号、密钥或线上服务。

### 5. 自己做一次 Reviewer

检查 `git diff`、`git diff --check`、错误和取消路径、资源是否关闭、公开文档和示例是否过期。确认没有无关重排、密钥、个人路径、日志或会话数据。报告时准确列出改动、验证命令及未验证部分。

## 开发与验证命令

项目要求 Python 3.12+，使用 `uv` 管理依赖和运行 Python 命令：

```bash
uv sync --dev
uv run pytest tests/test_agent_loop.py       # 按改动选择定向测试
uv run pytest                               # 需要时运行完整测试
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run tau --version
uv run tau -p "explain this repo"
```

- 先跑与改动最相关的测试；大改动、跨层改动或准备提交前再跑更广的检查。
- 文档改动至少检查 Markdown 代码围栏、链接、路径和 diff 空白；不需要为纯文档改动声称运行了代码测试。
- Web 文档站的 Node/npm 命令见 README 和 `website/package.json`；不要在 Python 层随意引入 Node 依赖。
- 若当前环境缺依赖、服务或凭证，说明阻塞原因和未执行的验证，不要临时连接真实服务来伪造通过结果。

## 测试与交付

- 功能或 bug fix 应增加/更新回归测试；测试应描述用户可观察行为或需要保护的不变量。
- 避免只测私有 helper 而不覆盖实际调用链；对事件、Session 和工具行为，验证最终消息/结果/entry 与关键事件。
- TUI/CLI 改动在单元测试外，按需做手工 smoke test，并记录真实观察到的结果。
- 面向实习展示的功能应提供可复现的运行步骤、示例输入/输出、关键设计取舍和已知限制；不把“使用了某项技术”当成项目价值。
- 不要为了简历堆叠功能。优先完成少量端到端、质量可靠、能解释问题与取舍的功能。

## Git 与安全

- 尊重当前分支、远端和现有本地改动；不要用 `reset --hard`、强制 checkout、清理命令或批量删除来解决普通问题。
- 用户已要求本个人仓库后续代码改动使用 Git 管理：改动前审查并提交已授权的既有成果作为基线；每个完成切片连同测试和 `dev-notes/` 单独提交，不再长期积累未提交代码。不要为做基线混入未经审查的无关改动或秘密。
- 本项目已确认的同步目标是个人 fork 的 `origin/bot`；提交前检查完整 diff、测试和秘密排除，推送后核对远端提交。更换仓库、远端或目标分支须重新确认；不强推、不改写已推送历史，不据此创建 PR、部署或发布。区分个人 fork 与 Tau 官方仓库。
- 不把 API key、OAuth token、`.env`、真实 session JSONL、用户私有消息或个人机器路径提交到仓库。
- Extension、工具和 shell 都可能以当前用户权限执行。工具白名单、提示词或项目 Trust 不是操作系统沙箱；涉及不可信代码时使用隔离环境，并避免加载真实凭证。
- 对外部插件、项目资源和模型输出保持不信任边界；不要因为它们能被导入或解析，就认定内容安全。

## 上游资料

- `README.md`：项目定位与架构概述。
- `CONTRIBUTING.md`：上游开发约定、分层、测试和 PR 要求。
- `dev-notes/`：既有设计与实现记录；必须对照当前源码，不把历史笔记自动视为现状。
- `website/content/`：当前用户文档与架构指南。
- GitHub issue #1：上游路线图参考，不替代本仓库用户明确提出的目标。
