# 缓存用量：上报来源、只读汇总与未知状态

## 解决的问题与范围

Tau 原有 `Usage.cache_read/cache_write` 会随助手消息保存，但字段缺失和明确返回 `0` 都归零。只把这些零值加到 `/status`，会错误地把“未报告”当成“没有命中”。

这次补充：

- 最近助手响应的输入/输出、缓存读取/写入 token、可确认的命中率。
- 当前会话已知缓存累计量、可判定记录数、可统计部分的加权命中率。
- 明确的 `0`、未报告、无标记旧记录/其他适配器、不可确认元数据等状态。

没有新增配置、模型调用、重试、费用估算、缓存控制参数或压缩行为；没有读取或修改真实私有配置、启动 Bot、连接真实服务。

## 调用链与职责

```text
OpenAI-compatible HTTP/SSE
  → tau_ai/openai_compatible.py
      保持原有 Usage 数值解析；增加安全的 usage_reporting 元数据
  → provider-neutral AssistantMessage
  → Harness / MessageEndEvent
  → SessionJournal 原有消息保存路径
  → PersonalAgent.cache_usage
      runtime/usage.py 从当前消息重建不可变统计
  → Telegram /status
```

原有 `Usage` 和 Tau 核心消息协议不增字段，journal 也不新增 entry 类型。使用已有 `AssistantMessageDiagnostic(type="usage_reporting")` 扩展点；不会把原始 usage、服务商响应、URL、密钥或提示词复制到该标记。

版本 1 的 `details` 契约：

| 字段 | 含义 |
| --- | --- |
| `version` | 整数 `1` |
| `input_tokens` | 明确上报的总输入量，含缓存；未知为 null |
| `output_reported` | 输出字段是否为有效非负整数 |
| `cache_read_reported` | 缓存读取字段是否为有效非负整数 |
| `cache_write_reported` | 缓存写入字段是否为有效非负整数 |

布尔值、字符串、负数等不冒充有效 token 数。缓存数和输出数仍读取原 `Usage`；保留原输入总量是因为归一化后的 `Usage.input` 是新鲜输入，缺失/不一致的原始总量不能靠相加证明。

Chat Completions 支持顶层/choice usage，沿用顶层优先、最后快照的原语义，不累加流块。沿用 `cached_tokens` 优先，null/缺失才回退 DeepSeek `prompt_cache_hit_tokens`；明确的 `0` 不回退。Responses 支持 completed/incomplete 终态的 usage。其他适配器本轮不新增上报标记，不能确认时不猜。

元数据不会进入后续模型请求的消息内容，不会改变 prompt cache 的模型输入。它也不计入 C1 的 token 粗估；原序列化字符保护依然计入消息所有元数据，因此新记录会比过去稍大。

## 如何理解 `/status`

示例（仅示意数字）：

```text
最近：输入 150 / 输出 6；缓存读取 90 / 写入 未报告 tokens；命中率 60.0%。
当前会话已知累计：读取 130（2/2 条可判定），写入 10（1/2 条可判定）；可统计部分命中率 52.0%（2/2 条）。
```

这个例子中，同一任务先调用工具再回答，形成两条助手响应：第一次输入 100、缓存读 40；第二次输入 150、缓存读 90。

- 单条命中率 = 缓存读取 / 总输入，**不把输出加入分母**。
- 累计命中率 = 可统计记录的缓存读取之和 / 这些记录的总输入之和，不是逐条百分比平均值。
- 分母缺失/为零、读缓存超过输入、已知读写缓存之和超过输入时，不显示虚假百分比。
- 无标记的历史正值仍计入已知缓存累计；其零值和原始输入上报来源未知，不倒推命中率。
- `2/4 条` 指当前四条助手响应记录只有两条可用于这项统计；不是四个 Telegram 任务，也不是四次物理 HTTP 请求。
- HTTP 错误、取消或本地错误可能没有 usage；不把它们冒充零命中。失败重试中未返回的计费用量也无法补齐。
- 尚未加载 Agent 时只显示“用量/缓存尚未载入”，不为查状态打开会话。

缓存信息来自供应商报告，不是 tokenizer 的实测或完整账单；缓存命中不会扩大上下文窗口，也不保证具体费用或延迟收益。C1 的容量粗估与这组用量独立。

## 持久化、恢复与安全边界

- 新标记随正常助手消息保存。旧行、ID、顺序、路由及请求去重身份不迁移、不重写；旧代码仍可读取已有诊断扩展字段。
- 统计没有独立持久计数器；重复查询、流块更新和重启恢复不会重复加数，新会话不会继承旧会话统计。
- `/status` 使用 Agent 内存快照，统计本身无 I/O、无模型调用、无 session 写入。正常 inbox/outbox 命令记录仍会写。
- 从 [C2.1](bot-c21-context-projection.md) 起，业务用量取完整已确认提交的原消息；C2.2 再加入已提交的摘要尝试，不把未确认尾部混入累计。无持久化 SDK 使用完整内存消息。这不是独立的完整计费审计账本。
- 只展示数值和固定标签，不展示消息正文、工具结果、原始诊断或私密路径。
- C2.1 已引入显式摘要投影；后续 [C2.2a](bot-c22a-summary-generation.md) 将完整业务助手消息与 finished 摘要尝试按日志顺序合并计量，不从短投影计数。失败/取消/未发布的已知摘要用量也保留，检查点 usage 不重复加数；无上报仍为未知。

## 代码与离线验证

阅读顺序：

1. `src/tau_ai/openai_compatible.py`：`_usage_reporting` / `_chat_usage_reporting` 及两个 parser。
2. `src/tau_personal/runtime/usage.py`：记录、校验、加权汇总和固定文本展示。
3. `runtime/agent.py` 的 `cache_usage`，以及 `channels/telegram/app.py` 的 `_context_status`。
4. `tests/test_openai_usage_reporting.py` 与 `tests/test_personal_usage.py`。

```bash
uv run pytest -W error tests/test_openai_usage_reporting.py tests/test_personal_usage.py
```

48 个新增离线测试覆盖两种 API、明确零值/未上报、DeepSeek 回退、usage 快照优先级、非法元数据、加权部分覆盖、403 无 usage、真实临时文件 read 工具链、Telegram 状态、旧日志只读兼容与恢复不重放。HTTP 对端均为 MockTransport；没有声称真实服务商已经返回缓存命中。

本轮验证：相关回归 `231 passed`（`-W error`）；全量 `TZ=UTC uv run pytest` 为 `2530 passed, 2 skipped`（Windows 专属测试跳过）；mypy 检查 145 个源文件通过。改动范围的 Ruff、格式与 diff 空白检查通过；Telegram app 原有格式基线未重排，也未顺手修复其他文件的用户注释格式问题。
