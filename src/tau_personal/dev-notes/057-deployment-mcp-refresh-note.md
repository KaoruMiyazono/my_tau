# 057 — 部署运维问题记录：变更 MCP 重启后旧会话历史导致模型未感知新工具

## 现象

在 `Aliyun_Ame` 上为 Karo 新增 `arxiv` 只读 MCP（`arxiv/search_papers`、`arxiv/get_paper`）并执行 `systemctl restart karo.service` 后，直接沿用重启前的 Telegram 会话向 Karo 询问 arXiv 论文：

1. 重启前该会话中 Karo 曾调用过 `mcp({})`，当时返回结果只有 `gmail/*`。
2. 重启后服务进程已正确加载最新的 `/root/.karo-data/tau/mcp-headless.json`，但 Karo 恢复了同一份原生 JSONL 会话历史，看到上下文里旧的 `mcp({})` 回执后没有重新调用 `mcp({})`，直接回答「只有 Gmail、没有 arXiv / 网页搜索」。
3. 用户提醒后，Karo 再次调用 `mcp({})`，立刻看到了新挂载的 `arxiv/search_papers` 与 `arxiv/get_paper`，并成功完成查询。

## 根因分析

- **服务端与宿主行为正常**：`CodingSessionHost` 重启恢复会话时，`_on_session_start` 已按预期重新加载最新的 `mcp-headless.json`，新 MCP 服务在执行层已经可用。
- **上下文惯性问题**：原生 JSONL 会话完整保留了重启前的工具调用记录；当新旧工具清单变化但未切换会话时，模型看到历史里的 `mcp({})` 结果会将其当成当前有效状态，跳过再次枚举。

## 部署与运维规范（SOP）

每次修改 `/root/.karo-data/tau/mcp-headless.json`（增删服务或工具）并执行 `systemctl restart karo.service` 后，按以下检查执行：

1. **验证挂载**：在 Telegram 发送 `/mcp status`，确认服务端已识别到最新服务与工具白名单（本地直查，零模型调用）。
2. **避免旧历史误导**（二选一）：
   - **推荐**：在 Telegram 发送 `/new` 开启新会话，彻底清空旧的 `mcp({})` 历史回执；
   - 若必须留在当前会话继续聊，首次使用新 MCP 时明确提示 Karo 重新执行 `mcp({})` 确认当前工具列表。
3. **验证只读包装器**：新增第三方 MCP 时，务必先通过真实握手核对 `annotations.read_only_hint`（例如 `@gongrzhe/server-gmail-autoauth-mcp` 未声明该字段，已通过 `/root/work/gmail-readonly-mcp.py` 包装隔离并仅透传 5 个只读工具）。

## 附带记录（arXiv 只读 MCP 边界）

- `arxiv/get_paper` 的必填参数名是 `arxiv_id`（不是 `id`）。
- `arxiv/search_papers` 与 `arxiv/get_paper` 基于 arXiv 官方 Atom API，返回的是**元数据与摘要级别信息**（标题、作者、日期、分类、链接与摘要），不下载或解析 PDF 全文。

## 后续可改进方向（暂未改代码）

- 在 `src/tau_personal/prompts/personal_agent.md` 的只读 MCP 条目中可补充一条约定：当用户提到某个外部来源但历史记录显示不可用时，先重新调用 `mcp({})` 核对当前清单，再下“不可用”的结论。
