# Personal Bot 单文件配置

## 直接怎么用

当前工作区已准备好 **`tau-personal.toml`**：字段名和说明都写好了，你只改等号右侧的值。这个本机文件已被 Git 忽略，创建权限为 `0600`，不要把填好的内容发到聊天或提交。

新 checkout 可以从公开模板创建，保留已存在的私有文件：

```bash
cp -n tau-personal.example.toml tau-personal.toml
chmod 600 tau-personal.toml
```

编辑私有文件，主要填写以下六项；数字 ID 不加引号，其他值放在引号中：

```toml
[telegram]
token = ""                  # 你的 BotFather Token
user_id = 0                 # 本人的数字 user ID
chat_id = 0                 # 允许的 private chat ID

[model]
api_key = ""                # 模型供应商 API key，不是 Telegram Token
name = ""                   # 支持工具调用的具体模型 ID
base_url = "https://api.openai.com/v1"  # 其他供应商需修改
# context_window_tokens = 128000       # 可选手动预算，优先于发现/目录；填写后跳过查询
# catalog_provider = "openai"         # 可选显式目录映射，不代表网关验证
discover_limits = true                # 启动时一次能力发现；/status 不发起请求
max_output_tokens = 4096               # 输出上限，同时作上下文回复预留

[runtime]
cwd = "."
data_dir = "~/.tau-personal"
```

空字符串和 ID `0` 是未填占位，程序会拒绝启动；不会用首个发送者自动补管理员。Telegram 的 user/chat ID 需要你核对自己发送的私聊消息，不是 Bot ID、Bot username 或显示名。

从项目根目录执行：

```bash
uv run tau-personal --config tau-personal.toml --check-config
uv run tau-personal --config tau-personal.toml --allow-host-tools
```

第一条只检查文件、字段和工作目录，不联网、不写运行状态、不证明密钥有效。第二条会连接真实 Telegram，并在授权请求到来后使用模型与工具。等待 `Telegram ready` 后发送新消息；Ctrl-C 停止。

**四工具仍以宿主用户权限执行，cwd 不是沙箱。**配置文件不能代替启动时的 `--allow-host-tools` 确认，也不支持把该许可偷偷写进 TOML。

## 路径和优先级

- 必须显式使用 `--config`，不会自动搜索当前目录里的配置，也不自动加载 `.env`。
- 使用 `--config` 时，Token、身份、模型等全部来自该文件；不与 `TAU_PERSONAL_*` 或旧 Tau 凭证合并。漏字段直接报错，不拿终端旧值顶上。
- `runtime.cwd` / `runtime.data_dir` 的相对路径以**配置文件所在目录**为基准，支持 `~`；不是以启动命令时的目录为基准。
- CLI 显式传入 `--cwd` / `--data-dir` 可以覆盖文件中的路径；CLI 相对路径按当前终端目录解析。
- 未写 `[runtime]` 时，cwd 默认配置目录，data_dir 默认 `~/.tau-personal`；未写 model.base_url 时默认 OpenAI 地址。
- 可选 `model.context_window_tokens` / `model.max_output_tokens` 用于 [C1 上下文粗估](bot-c1-context-budget.md)。手动窗口优先，否则尝试启动能力发现、精确内置目录匹配；不可靠则未知，不套用默认 128K。输出默认仍是 4096，窗口必须大于输出预留，二者为正整数。
- `model.discover_limits`：严格 TOML bool，默认 true；Telegram 与状态校验后，在当前模型端点至多查询一次 `/models`，设 5 秒合作式总 deadline，不生成、不重试、不跟随重定向。手动窗口存在时跳过；false 可完全禁用。
- `model.catalog_provider`：可选目录 provider ID，例如 `openai`。仅在模型 ID 精确匹配时使用；允许用户为网关显式选目录，但不证明网关容量。离线清单：`uv run tau-personal --list-models --provider openai`。详见[模型信息维护](bot-model-capabilities.md)。
- 文件必须是 TOML，未知 section/字段和错误类型拒绝，避免拼错字段时静默使用默认值。
- 只读取数据，不执行 Python、Shell、变量替换或 `source`；`"${KEY}"` 不是变量引用，只会是字面字符串。

原有环境变量方式仍可使用，但要**不传 `--config`**并显式给出 cwd：

```bash
uv run tau-personal --cwd . --check-config
uv run tau-personal --cwd . --allow-host-tools
```

这个兼容入口仍要求专用的五个必填环境变量，见 [G4 指南](bot-g4-telegram.md)。两种方式二选一，不混配。模型信息可选 `TAU_PERSONAL_CATALOG_PROVIDER` 与 `TAU_PERSONAL_DISCOVER_MODEL_LIMITS`；后者仅接受小写 `true` / `false`，默认 `true`。文件模式不读取这些环境值。

## 参考 Akashic：借鉴了什么、没有复制什么

本轮核对了参考 checkout 的 `config.example.toml`、`agent/config.py` 和 `agent/plugin_composition/config_input.py`：

- Akashic 当前顶层 TOML 只接受 runtime.workspace；模型与其他插件配置不在这个顶层文件里。
- 插件使用固定 JSON 输入，秘密通过私有凭据引用另行保存，并有显式迁移/备份边界。
- 借鉴的是**明确入口、字段归属、严格校验、私有配置与公开模板分开、失败不盲目回退**。
- 本项目目前只有一个个人 Telegram 应用，因此采用一个显式 TOML。没有复制插件配置程序、凭据引用系统、迁移/备份框架或 Web 配置平台，也没有引入 Akashic 依赖。

配置实现现在位于 `application/config.py`，资源启动位于 `application/cli.py`，根 `cli.py` 保留原入口转发，详见 [代码布局](bot-code-layout.md)。

使用 Python 3.12 已有的 `tomllib` 解析，沿用原 `load_environment()` 的 Token/URL 校验逻辑（只是把文件字段传入校验，不读取真实环境变量）。没有新增依赖或修改 Harness。

## 秘密边界

- **该文件是明文，不是加密凭据库。**`0600` 和 Git ignore 不能抵挡当前 OS 用户或已获宿主权限的工具。
- 默认私有文件、常见同名前缀备份/临时文件已忽略；公开模板名为 `tau-personal.example.toml`，可纳入版本控制。
- 若改用别的文件名/路径，需要自行保护权限与 Git 忽略规则，建议放在仓库外。
- 程序不回显 Token、API key、base URL 的 repr；TOML 错误不直接输出可能含秘密的源行。不要为了排错公开完整文件。
- 文件不被写入模型 system prompt。工具有完整宿主权限，仍应使用专用账号/隔离环境，不承诺恶意代码读不到密钥。
- 不自动覆盖或重写配置；修改后停止并重新启动程序，不提供热加载。

## 验证入口

```bash
uv run pytest tests/test_personal_config.py tests/test_telegram_cli.py tests/test_package_metadata.py
uv run ruff check src/tau_personal/application tests/test_personal_config.py
uv run mypy
```

测试只读取临时配置和公开模板，不读取你填写后的本机配置；覆盖类型/未知字段/占位拒绝、错误脱敏、文件相对路径、CLI 覆盖、不混用环境变量、只读检查及启动权限开关。

本轮实际结果：新增 28 项配置测试；配置/CLI/打包共 47 项以 `-W error` 通过，连同 Agent/Session/工具/Provider 等定向回归共 621 项通过；mypy 与改动文件 Ruff/格式通过。临时假配置的真实 CLI `--check-config` smoke 通过，确认未创建状态目录。Git 忽略、私有文件 `0600` 与 wheel 不打包私有配置均已核对。未读取本机配置值，也未运行真实服务。

本轮未重新运行全量 pytest/文档站构建；G5 阶段的 UTC 全量结果和原生时区 TUI 既有失败仍是历史记录，源码学习注释的既有 lint/格式告警未顺手修改。

实际 Telegram/模型联调仍按 [G5 实机清单](bot-g5-acceptance.md) 逐项观察，不把填好配置或离线通过当成线上验收完成。
