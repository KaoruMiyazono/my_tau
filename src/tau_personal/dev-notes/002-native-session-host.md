# S2 — 薄 CodingSession host

## 开始前计划

在 Telegram 之前先证明 native coding session 可嵌入：prepare/adopt、真实文件工具、恢复不重放、原生压缩和 Extension hook。只消费 public API，不引入另一套会话日志/投影/摘要状态。

## 实现与取舍

- `host.py` 借用显式 Provider，创建独立 TauPaths/SessionManager/JsonlSessionStorage；native session 是消息、工具和持久化的唯一 owner。
- 单模型的显式容量传入原生 ProviderSettings/ProviderConfig metadata。没有另写估算器/目录/模型发现。
- 确认 native 静态 Provider + metadata + runtime_provider_config=None 可行，不触发凭证重载；由外部调用者负责 Provider 配置及关闭。
- `/new` 对应的 host 操作以 public prepare/adopt 新建 native Session，再关闭旧对象。刻意不调用会重新按 provider settings 解析凭证的 native new_session。Agent 会话创建/恢复和 JSONL 仍由 Tau 完成。
- 固定会话标题避免首条 prompt 额外调用模型命名。准备失败不偷偷重建丢失的已索引 transcript。
- 显式 headless trust；默认 decline 项目资源。资源根和 agents_root 均在新数据目录，默认禁用 Skills/外部 Extensions，显式扩展可 opt-in；NullUiBridge 不支持交互式对话/组件。
- prompt 消费 native events 选取最终 AssistantMessage；错误只反馈固定类型，不回显 error body。compact 只反馈计数，不回显摘要。
- status 复用 native context_usage/session_stats。原生零值不具备旧方案的报告覆盖率语义，不能声称零即平台未计费。

## 验证

- 内部离线测试 **11 passed**，包含真正执行 write、恢复后不重放、两段 native session、新旧历史保留、native compact、Extension turn_end、declined AGENTS、错误不回显、单 owner、取消清理、丢失 transcript 拒绝。
- native coding-session/tool-turn/extensions 相关测试 **341 passed**（`-W error`）。
- Ruff/format、生产源码 strict mypy（排除测试）和 diff 空白通过。
- 最初尝试了不存在的 test_session_preparation.py，pytest 无测试执行；随后改为真实存在的三个 native 文件运行，未将失败命令冒充通过。

## 保留的原生限制

native compaction 的预算、stop reason、隐藏失败证据、未发布摘要用量并非旧 personal C2 的严格协议；本步不修改核心去复刻。native overflow recovery 即使阈值自动压缩关闭也可能请求摘要/继续运行。状态默认 configured catalog，而非在线容量验证。

没有启动 Bot、读真实配置/会话/凭证或访问实际模型。S2 尚无 Telegram 入口。
