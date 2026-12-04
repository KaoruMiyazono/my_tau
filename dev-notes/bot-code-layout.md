# Personal Agent 代码布局与本轮结构整理

本文记录 R0 的职责目录整理，不实现新 Agent 能力；后续已增加 [C1 上下文粗估](bot-c1-context-budget.md) 与[缓存用量展示](bot-cache-usage.md)。开发方向见 [下一阶段 Vibe Coding 政策](bot-next-vibe-coding-policy.md)。

## 1. 当前目录

```text
src/tau_personal/
  __init__.py                  # 稳定顶层导出：PersonalAgent、Worker、Store 等
  __main__.py                  # python -m tau_personal
  cli.py                       # 原 CLI/import 入口的薄转发，不放业务实现
  py.typed
  application/
    __init__.py
    cli.py                     # 参数、进程锁、资源创建/关闭、退出与安全错误输出
    config.py                  # RuntimeConfig、TOML/环境解析与校验
  runtime/
    __init__.py
    agent.py                   # Harness 封装、预算、事件消费与取消
    compaction.py              # C2.2a：摘要材料、预算上限与安全结果
    context.py                 # C1：Tau 粗估复用、只读用量与逐请求预算门禁
    models.py                  # 模型能力：显式/发现/目录来源、预算解析与离线清单
    diagnostics.py             # D1：固定分类、结构化状态码与安全请求诊断
    usage.py                   # 供应商缓存用量：上报来源校验、只读汇总与展示
    conversations.py           # PersonalSessionStore：路由与 Agent 生命周期缓存
    requests.py                # 请求身份、outcome、RequestLedger
    worker.py                  # 单会话有界 FIFO、取消控制、任务监督
  persistence/
    __init__.py
    session.py                 # SessionJournal、标准 entry、恢复与提交协调
    projection.py              # 来源计划、版本化跨度政策、摘要投影与检查点校验
    evidence.py                # 异常元数据提取、固定渲染与证据摘要
    material.py                # 不可变的 v1/v2 摘要材料/系统提示协议，生成与恢复共享
    summary.py                 # C2.2a：摘要尝试、来源审计与 usage 元数据
  channels/
    __init__.py
    telegram/
      __init__.py
      client.py                # Bot API HTTP、错误元数据与文本切分
      app.py                   # 本人私聊鉴权、命令、polling/sending/watchers
      state.py                 # Telegram inbox/outbox 日志与恢复状态机
```

包初始化文件只标明职责，不启动进程、不加载用户配置、不创建客户端。没有预建空的 context/memory/plugins 框架目录。

## 2. 依赖方向与文件归属

```text
application.cli ──→ application.config
       │
       ▼
channels.telegram.app ──→ runtime.agent / conversations / worker / requests
       │                                  │
       ▼                                  ▼
channels.telegram.state ───────────→ persistence.session
       │                                  │
       ▼                                  ▼
channels.telegram.client           tau_agent.session 原语
```

- `runtime/` 不识别 Telegram 字段、slash command、CLI 或私有配置文件。
- `persistence/` 不导入 runtime、channel 或 application，只负责规范历史和提交恢复。
- TelegramState 落盘不等于它属于底层 SessionJournal：它包含平台输入/发送语义，因此留在 channel owner 下。
- RequestLedger 也会持久化，但请求执行语义归 runtime，不因使用 JSONL 就搬进一个通用数据库层。
- **PersonalSessionStore 放在 runtime/conversations，而不是 persistence/store**：它既读写路由，又创建和缓存 PersonalAgent；把它放在底层持久化目录会形成 runtime 与 persistence 的双向依赖。此处只调整归属，不拆改行为。
- `application.config` 可以校验平台 Token；但解析配置不运行渠道或发现凭证。创建和关闭资源仍属于 application.cli。

`tau_agent`、`tau_ai`、`tau_coding` 没有因为本轮改目录而被重构。后续上下文策略优先放在 personal 应用的明确 owner 中，真正出现跨应用通用需求再讨论下沉。

后续[模型能力接入](bot-model-capabilities.md) 在 `tau_ai/openai_model_limits.py` 新增可选元数据适配器，复用原 OpenAI 生成适配器与模型限制协议；仅 personal 启动器选用它，不改变原 Tau CLI/TUI 的请求行为。目录选择、网关映射与优先级仍归 `runtime/models.py`，不下沉为通用 Provider 政策。

## 3. Python 导入迁移表

| 原位置 | 实现的新位置 |
| --- | --- |
| `tau_personal.agent` | `tau_personal.runtime.agent` |
| `tau_personal.worker` | `tau_personal.runtime.worker` |
| `tau_personal.requests` | `tau_personal.runtime.requests` |
| `tau_personal.store` | `tau_personal.runtime.conversations` |
| `tau_personal.session` | `tau_personal.persistence.session` |
| `tau_personal.telegram_app` | `tau_personal.channels.telegram.app` |
| `tau_personal.telegram_client` | `tau_personal.channels.telegram.client` |
| `tau_personal.telegram_state` | `tau_personal.channels.telegram.state` |
| `tau_personal.cli` 的配置实现 | `tau_personal.application.config` |
| `tau_personal.cli` 的启动实现 | `tau_personal.application.cli` |

对外保留：

```python
from tau_personal import PersonalAgent, PersonalAgentConfig, PersonalSessionStore
from tau_personal import ConversationWorker, AgentRequest, RequestIdentity
from tau_personal.cli import main, RuntimeConfig, load_config_file, load_environment
```

`tau-personal` entry point 仍是 `tau_personal.cli:main`；`python -m tau_personal` 不变。根 cli.py 仅转发同一实现对象，避免因为路径变化让现有启动命令失效。

其他旧的扁平子模块不逐个建立兼容壳：目前未作为独立稳定 SDK 发布。若你保存过直接导入 TelegramClient 的临时查询脚本，按上表更新；推荐普通调用方使用顶层导出。测试中需要 monkeypatch 启动实现时，应 patch `tau_personal.application.cli`，而不是转发模块里的同名引用。

测试文件仍保留 `tests/test_personal_*.py` / `test_telegram_*.py`，不同时改变现有 pytest 入口和大量命令文档。打包测试检查完整新目录、CLI entry 和私有配置不进 wheel；布局回归检查稳定导出与显式依赖边界。

## 4. 运行与真实数据保持什么

以下不变：

- 配置文件名、TOML 字段、文件相对路径语义与环境兼容模式。
- 必须显式 `--config`、必须确认 `--allow-host-tools`。
- 默认数据根目录及 sessions/routes/requests/telegram 路径。
- JSONL 的 entry 类型、字段、namespace、版本、身份摘要、parent 链。
- 先鉴权后接纳、取消清理、请求不重放、未知送达不盲目重发。
- 模型调用预算和现有上下文字符硬限制；没有添加 compaction。

**真实配置不移动、不读取；真实会话/进程不操作。**纯 Python 路径变化不是数据迁移，不运行格式升级或启动清理。

若你当前还运行旧 Bot，先在原终端 Ctrl-C 并等待退出，然后在项目根目录手动重启：

```bash
uv run tau-personal --config tau-personal.toml --check-config
uv run tau-personal --config tau-personal.toml --allow-host-tools
```

保持原 data_dir，不要为了目录调整重新创建数据根目录或删除去重日志。等 `Telegram ready` 后发送新消息；这不是热更新，本轮没有替你运行上述真实启动命令。

## 5. 行为不变的证据如何核对

1. 整理前个人 Agent/Telegram/打包基线 201 项通过；既有 5 处 E501、4 个格式告警明确保留。
2. 搬移模块只更新导入，配置的类/函数从原 cli 提取；用 AST 比较排除位置和 import 后的实现，另核对讲解注释。
3. 在临时目录用旧代码生成会话、请求账本和 outbox，并真正执行一次受控 Shell 追加。
4. 新代码读取同一临时数据：重复消息产生 0 次模型调用，新消息沿用原 session；4 个 JSONL 既有字节前缀保留，Shell 计数仍为一次。
5. 原有定向测试、全量适用检查、CLI smoke 和 wheel 验证独立报告，不把搬目录成功当成所有新功能已实现。

本轮结果：新增 3 项布局/导出边界回归，相关 204 项以 `-W error` 通过；`TZ=UTC uv run pytest` 全量 **2448 passed、2 skipped**（Windows/PowerShell 项）。mypy 143 个源码文件通过；CLI help/version 和临时假配置的只读检查通过。原生时区的既有 TUI 日期断言问题沿 G5 记录，本轮未改 TUI 或系统时区。

原有 5 处 E501 和 4 个文件的格式告警随讲解注释保留；排除对应基线文件的 Ruff/格式检查通过，不声称原始全仓完全无告警。

这些证据只保护本轮重构边界，不等于上下文管理、真实账号、生产部署或任意历史数据都已验证。
