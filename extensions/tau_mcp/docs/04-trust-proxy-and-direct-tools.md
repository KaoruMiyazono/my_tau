# 第 4 篇：Fail-Closed 信任审批、单代理工具、Direct Tools 与 `/mcp` 命令

> **对应源码**：[trust.py](../trust.py) · [proxy_tool.py](../proxy_tool.py) · [direct_tools.py](../direct_tools.py) · [commands.py](../commands.py)  
> **阅读目标**：掌握安全审批的两道闸门、单一 `mcp` 代理工具如何省下上万 token、以及 `directTools` 和 `/mcp` 命令的交互边界。

---

## 1. 两道 Fail-Closed 安全闸门（`trust.py`）

Fail-Closed 的意思是：**只要无法证明可信或无法弹窗确认，就默认拒绝，绝不悄悄放行。**

```mermaid
flowchart TD
    Req["发起 MCP 工具调用"] --> G1{"① 项目级 server?"}
    G1 -->|"否 (user 级)"| G2{"② approveTools 命中?"}
    G1 -->|"是 (project 级)"| P1{"project_trusted 且已审批当前 config_hash?"}
    P1 -->|"否 (无 UI 且非 allow)"| Deny1["直接阻断 PermissionError"]
    P1 -->|"否 (有 UI)"| Ask1["ui.confirm 弹窗 -> 同意后写入 mcp-trust.json"]
    P1 -->|"是"| G2
    Ask1 -->|"同意"| G2
    Ask1 -->|"拒绝"| Deny1
    G2 -->|"否"| Run["执行 session.call_tool()"]
    G2 -->|"是"| Ask2["ui.confirm 弹窗确认参数与 Hints"]
    Ask2 -->|"同意"| Run
    Ask2 -->|"拒绝 / 无 UI"| Deny2["阻断执行 PermissionError"]
```

- **第一道（Server 级，`ProjectTrustStore`）**：审批记录按 `(canonical_cwd, server_name, config_hash)` 存在 `~/.tau/mcp-trust.json`。仓库里 `.mcp.json` 的命令或参数只要改了一个字符，哈希就变，必须重新审批。
- **第二道（Tool 级，`approveTools`）**：支持 `"none"`、`"destructive"`（`destructive=True` 或 `read_only=False`）、`"all"`、以及通配符列表（如 `["delete_*"]`）。

---

## 2. 单代理工具 `mcp` 与 Output Guard（`proxy_tool.py`）

默认只向模型注册 1 个 `mcp` 工具，按传入参数分发到 9 种模式：

- **零连接模式**（直接读缓存）：`{}`（status）、`{server}`、`{search, regex?, limit?, offset?}`、`{describe}`、`{instructions}`、`{resources}`
- **联网/拉进程模式**：`{connect}`、`{tool, args}`、`{readResource, server}`

**三个体验关键细节**：
1. **`instructions` 首次 `describe` 自动注入一次（省 token 又不盲）**：不把所有 server 的 `instructions` 常驻塞进 System Prompt；而是在 `build_mcp_proxy_tool()` 内维护本会话的 `seen_instructions` 集合——模型首次 `mcp({"describe": ...})` 某个 server 的工具时，自动在 schema 末尾附带 `Server Instructions:` 原文，同 server 后续再次 `describe` 不再重复输出；`mcp({"connect": ...})` 返回里也会提示存在 `instructions`，随时可用 `mcp({"instructions": "<server>"})` 复查。
2. **Output Guard（`_guard_text`）**：MCP 工具返回超过 `output_guard_max_chars`（默认 24,000 字符）时，不直接塞爆上下文，而是截断返回并在 `/tmp/tau_mcp_outputs/` 落盘完整内容，把文件路径告诉模型按需 `read`。
3. **紧凑 TUI 渲染（`_render_mcp_call` / `_render_mcp_result`）**：折叠态只展示首行摘要和 `(+N lines)`，调用行以 `▸ ` 开头适配 Tau TUI 的实时旋转动画。

---

## 3. Direct Tools 提升（`direct_tools.py`）

当某个高频工具配置了 `"directTools": true` 或 `"directTools": ["ping"]` 时：
- `build_direct_tools()` 在 `setup(tau)` 阶段直接读 `mcp-cache.json`，把它们包装成标准 `AgentTool` 注册给 Tau。
- 执行时依然走 `manager.call_tool()` 和 `convert_mcp_call_result()`，**完全复用**信任门禁、`approveTools` 审批、进度回调和 Output Guard，没有任何安全旁路。
- `seen_names` 预置 `{"mcp"}`，防止某个 MCP 工具名字也叫 `mcp` 把代理工具覆盖掉。

---

## 4. `/mcp` 斜杠命令的同步-异步桥接（`commands.py`）

Tau 规定斜杠命令处理器必须是**同步函数**（`def handle_mcp(args, context)`）：
- 纯查询命令（`/mcp status`、`/mcp tools`）和本地写文件命令（`/mcp disable`、`/mcp enable`）直接同步返回字符串。
- 需要联网的命令（`/mcp connect`、`/mcp reconnect`、`/mcp disconnect`）通过 `asyncio.get_running_loop().create_task(...)` 丢到后台异步执行，完成后通过 `context.api.notify(...)` 弹窗通知结果。
- `/mcp disable <server>` 和 `/mcp enable <server>` **只向 `<cwd>/.tau/mcp-adapter.json` 写入 `{"mcpServers": {name: {"disabled": true/false}}}`**，绝不修改原配置文件，也绝不把原配置里的 Token 抄进项目目录。

---

## 本篇自检题

1. 为什么 `/mcp disable api` 宁可单独写 `<cwd>/.tau/mcp-adapter.json` 并提示 `/reload`，也不直接修改 `~/.tau/mcp.json`？
2. 如果某个 `directTools` 提升出来的一级工具被配了 `approveTools: "destructive"`，模型直接调用它时会绕过审批吗？为什么？
3. 在无 UI 模式（`tau -p`）下，项目 `.mcp.json` 里的 server 为什么默认连不上？如果用户明确信任并希望在自动化脚本里放行，应该把 `"projectServers": "allow"` 配在哪个文件？
