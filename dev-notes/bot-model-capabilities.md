# 个人 Bot：模型能力接入与信息维护

## 1. 解决什么问题

C1 已有每次 Provider 请求前的输入粗估，但个人应用没有继承完整 CodingSession 的模型目录与能力解析。因此之前省略 `context_window_tokens` 就只能显示未知，不是 Tau 无法提供容量。

现在复用 Tau 自带数据和 `ModelLimitsProvider` / `ModelCatalogProvider` 可选契约，不搬入 CodingSession，不再维护另一份手写模型数字表。`/status` 同时显示：

- 采用的总窗口及来源；Provider 有可用比例时，另列标称窗口和实际采用窗口。
- 输出上限参考及其独立来源、本地回复预留、输入预算。
- 已匹配的公开目录模型、目录推理/输入模态信息、启动能力发现状态。
- 原有投影粗估、字符保护、完整历史与摘要次数、实际已知 usage。

**模型窗口不等于已使用 token、账号余额、准确计费或一次成功的最大长度验证。** 目录和端点声明也可能过期/错误，状态不把它们写成已实测保证。

## 2. 解析优先级与匹配边界

| 优先级 | 来源 | 规则 |
| --- | --- | --- |
| 1 | `model.context_window_tokens` | 用户显式本地总预算；存在时跳过启动能力请求，不自动提高 |
| 2 | 当前 Provider 能力声明 | 启动时一次；精确选中模型，采用 `effective_context_window`，保留标称窗口 |
| 3 | Tau 内置目录 | 精确 provider serving endpoint + model ID；仅对当前 OpenAI-compatible 适配器做自动端点匹配 |
| 3（显式映射） | `model.catalog_provider` | 用户指定目录 provider，模型 ID 仍须精确匹配；允许网关借用参考值，但标记为未验证映射 |
| 4 | 未知 | 不继承 Tau CodingSession 的 128K fallback，不按名称/前缀/大小写猜 |

自动端点匹配只规范化 scheme/hostname、默认端口和尾部 `/`；路径区分大小写，不接受空白/控制字符、userinfo/query/fragment，不按域名或路径前缀匹配。同名模型出现在多个匹配项时不擅自选一个。

例如官方 OpenAI 端点上的 `gpt-4.1` 可以从内置目录读取；`https://gateway.invalid/v1` 上的同名 ID 不行。后者只有当前端点明确返回容量、用户主动指定目录映射或手动填写窗口，才得到已知预算。

目录内容来自 `builtin_catalog()`，不是 `effective_catalog()`：不加载 `~/.tau` 设置、用户刷新缓存、凭证、扩展或账号模型列表。

## 3. 当前 OpenAI-compatible 能力查询

个人启动器选用可选的 `tau_ai.openai_model_limits.OpenAICompatibleModelLimitsProvider`。它继承原生成适配器，**不修改原 `OpenAICompatibleProvider`，原 Tau CLI/TUI 不会因此自动多发查询**。

顺序：

```text
CLI 显式配置与进程锁、创建资源
  → Telegram getMe / webhook 校验
  → Telegram 状态加载与绑定校验
  → 一次模型能力发现（有手动窗口或 disabled 则跳过）
  → 启动发送/轮询
  → 普通 prompt 或 /compact 排入原 Worker
  → 用解析后的窗口构造 PersonalAgentConfig
  → C1 逐 Provider 请求门禁（包括工具结果后的请求）
```

默认适配器只向当前配置/认证解析后的 `<base_url>/models` 发一次 GET：

- 沿用当前认证、显式 headers、认证覆盖端点和模型 alias，不发送历史、system、工具、摘要材料或 session ID。
- 不生成、不调用工具、不跟随重定向、不做应用级重试；借用 client 也强制 `follow_redirects=False`。
- 包括认证解析/下载在内设 5 秒合作式总 deadline，响应解码后正文最多 8 MiB；超时取消并等待该调用退出。借用 Provider/认证解析器必须响应取消，不能把 Python 取消标记当成强制墙钟隔离。
- 要求 `{ "data": [...] }`，只取精确 ID 的唯一一行；重复 ID 拒绝，缺模型/容量返回未知。
- 仅识别明确的 `context_window`、`context_length`、`max_model_len`；根行与 `top_provider` 有多个有效值时取较小值。
- 输出上限只识别 `max_output_tokens` / `max_completion_tokens`；**不把含糊的 `max_tokens`、单独 `max_input_tokens` 或字符串 `500K` 当总窗口**。
- 只接受严格正整数，拒绝 bool/float/数字字符串；发现数字上限为十亿 tokens，异常值不用于放宽预算。
- 401/403/404/429/5xx、网络错误、缺字段和无效 JSON 均保留目录来源或未知，不切 Provider、不重试。
- 如果有效服务端窗口不大于回复预留，或明确的服务端输出上限小于配置回复上限，则停止启动，提示降低 `max_output_tokens`；不隐藏这个已知冲突并退回更大的目录。

标准 OpenAI `/models` 常常只有模型 ID，没有容量字段：此时使用精确匹配的目录，**不是声称服务端查询已验证容量**。自定义网关若也只返回 ID，仍不能凭空得知其限制。

SDK 注入 Provider：有 `ModelLimitsProvider` 时优先调用它；仅有 `ModelCatalogProvider` 时发现一次并精确取选中模型的 limits，不同时调用两个接口。私有账号模型的 name/其他条目不回显、不保存。`TelegramSettings.discover_limits` 对直接 SDK 注入默认 false，调用方可明确启用。

`PersonalAgent` 本身不隐式联网；直接 SDK 使用者可先调用 `catalog_model_info()` / `discover_model_info()`，再将解析后的窗口传入配置。借用 Provider 的实际输出参数、认证解析器自身行为仍由注入方负责。

## 4. 配置与查看

只更新了公开模板，未读改本机 `tau-personal.toml`。已有私有文件没有新键也能使用：发现默认启用，手动窗口仍优先。

```toml
[model]
# 保留已有的 api_key / name / base_url，不要公开它们。
discover_limits = true
# catalog_provider = "openai"       # 可选：显式网关目录映射，ID 必须能匹配
# context_window_tokens = 500000    # 可选：本地手动预算，存在则不查询
max_output_tokens = 4096
```

500000 总窗口、4096 预留时，输入预算是 **495904**，不是 500000。`/status` 会显示 `500000（500K）`；K/M 使用十进制，精确整数同时保留。

```bash
# 完全离线：不需要配置、凭证、工作目录，也不创建状态
uv run tau-personal --list-models --provider openai
uv run tau-personal --list-models --provider deepseek
# 不过滤则列出全部公共目录，包括当前 Bot 未接入的其他 API 类型
uv run tau-personal --list-models
```

每行一个 JSON，包含 provider ID/kind、API 类型、模型 ID/名称、上下文/输出上限、reasoning、input、公开 docs URL 和 `tau_bundled_catalog` 来源。不输出 base URL、headers、key_env 或任何私有配置。目录中的其他 Provider/API 不会因此自动成为 Bot 可用后端。

`--check-config` 仍然完全离线、不请求 `/models`、不写状态；可显示手动/内置目录参考，并标记发现尚未执行。`/status` 仅读取启动快照，不重新查询、不打开未加载会话；需重启服务才刷新启动快照，本轮没有自动刷新或后台任务。

环境模式可选：

- `TAU_PERSONAL_CATALOG_PROVIDER`：精确公共目录 provider ID。
- `TAU_PERSONAL_DISCOVER_MODEL_LIMITS`：仅 `true` / `false`，默认 `true`。

文件模式不与环境模式合并。新配置键不兼容不认识它们的旧 reader；需要回退代码时显式移除新键，**不要删除历史或账本**。

## 5. 怎样维护模型信息，而不是堆一张过期表

实际数据 owner 保持一份：

- `src/tau_coding/data/catalog.toml`：Tau 自有 provider/transport 数据、生成输入与回退。
- `src/tau_coding/data/models-dev-catalog.json`：已提交、可离线使用的 models.dev 生成快照。
- `src/tau_coding/models_dev.py` / `scripts/generate_models.py`：现有生成与兼容规则。
- `runtime/models.py`：只负责 personal 来源/匹配/预算政策，不再复制各模型的容量数字。

维护流程：

1. 确认 provider、实际 serving endpoint/API、**精确模型 ID** 及限制口径；优先核对服务商文档和当前端点声明，不只看营销名称。更新输出额度时区分 reasoning 是否计入。
2. 更新/审查 Tau 现有目录生成输入与快照。手写 `catalog.toml` 不代表一定覆盖生成数据，要按 loader 的最终结果验收。
3. 需要刷新时，显式执行现有生成器；默认会访问公开 models.dev 与 NVIDIA 元数据地址，**不是服务启动动作，本轮未执行此在线刷新**。推荐先输出临时文件审 diff，而非无审查覆盖全部目录。
4. 可用两个本地公开 JSON fixture 完全离线生成候选：

   ```bash
   uv run python scripts/generate_models.py \
     --source /tmp/models-dev.json \
     --nvidia-source /tmp/nvidia-models.json \
     --output /tmp/review-model-catalog.json
   ```

   输入文件需事先准备；不要放私有账号响应或凭证。候选不会自动装入运行进程。

5. 审查容量/输出/模型删除/协议变化与来源，再采用快照；运行目录与 personal 能力测试，用离线 CLI 导出确认最终值，连同事实依据、日期与测试单独提交。

本次**接入的是仓库已有快照，不宣称已经逐个在线核实或更新为全球最新型号**。以后更改这份共享数据将同时影响使用它的 Tau 功能，须审查完整 diff；不在个人应用里另建未经核验的官方容量表。内置目录随代码更新，端点能力只保留本次进程内快照，不将账号目录写入磁盘。

## 6. 明确不变

- 容量只接到原 C1 输入投影门禁；字符/token 粗估不等于 tokenizer 或计费用量。
- 原 200000 投影序列化字符保护仍在；500K 窗口不代表可以发送 500K token 的个人会话。
- 输入字符/回合/时限、C2 摘要输入/输出上限没有自动放宽。
- 目录 image/reasoning 元数据只展示；Bot 仍仅文本，不自动改变请求 API、thinking 设置、工具能力或输出参数。
- `auto_compact_token_limit` 不启动自动压缩；C3、长期记忆、后台压缩仍不在范围内。
- 不删除历史、不改 checkpoint/summary/request/outbox 格式，不改变取消、重试与未知副作用禁止重放。
- 元数据 HTTP 请求不是用户模型生成，不计入业务/摘要 usage。实际 generation usage 仍来自原上报标记与会话记录。
- 错误只转安全状态/结构化 HTTP 数字；不回显正文、原始错误、私有模型别名/名称、端点或本机路径。不做全局日志脱敏承诺。

## 7. 验证记录

新增 `tests/test_openai_model_limits.py` 与 `tests/test_personal_models.py`，覆盖真实可选适配器的 MockTransport、严格字段与 ID、认证/alias、最小路由限制、重定向/重试拒绝、下载/超时/取消、精确目录与网关映射、手动优先、可选发现接口、启动到 `/status` 与 Worker 真门禁、配置类型及离线清单。

最终结果：

- 新增 **66 项**测试（可选适配器 28、personal 能力/配置/启动 38）。
- `uv run pytest -q -W error tests/test_personal*.py tests/test_telegram*.py tests/test_openai_model_limits.py tests/test_openai_usage_reporting.py`：**470 passed**。
- `TZ=UTC uv run pytest`：**2717 passed，2 skipped**；跳过项为需要 Windows/PowerShell 的既有 updater 测试。首次全量因工具 120 秒期限中止，放宽工具期限重跑完成；复查补齐边界后再次全量通过。
- `uv run mypy`：**151 source files**；改动 Python 的 Ruff 检查、除渠道文件既有格式基线外的格式检查、`git diff --check` 通过。
- 真实 CLI 与 `python -m tau_personal` 的离线清单 smoke 分别成功列出 OpenAI 37、DeepSeek 5 项；这只是本次打包快照计数，不是服务商永久承诺。
- 修改文档的相对链接与代码围栏检查通过；原未跟踪 D1 学习笔记未修改、未纳入提交。

所有模型/Telegram 网络为 MockTransport/Fake，配置来自临时 fixture；未读取本机凭证配置、未启动真实 Bot、未调用真实模型或 Telegram。未做本次真实服务验收，亦未在线刷新整份模型快照。
