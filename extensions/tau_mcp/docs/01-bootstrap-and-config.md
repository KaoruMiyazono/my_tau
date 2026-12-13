# 第 1 篇：两阶段启动、8 层配置合并与 URL 凭证隔离

> **对应源码**：[extension.py](../extension.py) · [types.py](../types.py) · [config.py](../config.py)  
> **阅读目标**：搞懂 Tau 为什么把扩展启动拆成 `setup` 和 `session_start` 两阶段，以及配置文件合并时如何防“恶意项目偷走全局 Token”。

---

## 1. 为什么必须拆成“两阶段启动”？

Tau 启动一个会话的真实先后顺序如下：

```mermaid
flowchart TD
    A["① CodingSession.load() 调用 extension_runtime.load()"] --> B["② 同步执行 setup(tau)：读缓存、注册工具和 /mcp 命令"]
    B --> C["③ compose_tools() 锁死模型可见的一级工具列表"]
    C --> D["④ bind(session) + 宿主机挂载 UI Bridge"]
    D --> E["⑤ 异步触发 session_start：拿到真实 cwd / project_trusted / ui.confirm"]
```

- **阶段 1（`setup(tau)`，同步）**：此时会话还没绑定、UI 还没起来，**只能读 `tau.context.paths`**，不能读 `context.cwd` 或发网络请求。我们在这个阶段同步读本地 `~/.tau/mcp-cache.json`，注册 `mcp` 代理工具和已缓存的 `directTools`。
- **阶段 2（`_on_session_start`，异步）**：拿到真实的 `context.cwd`、`context.project_trusted` 和 `context.ui.confirm` 后，**原地更新同一个 `manager` 实例**（`update_config` / `set_cwd` / `set_project_trusted` / `set_ui_confirm`），再启动后台生命周期循环和 `eager`/`keep-alive` 连接。

> **为什么原地更新而不是重新 `new` 一个 `manager`？**  
> 因为在阶段 1 注册好的 `mcp` 工具、所有 `directTools` 和 `/mcp` 命令的闭包都已经捕获了同一个 `manager` 引用；原地更新才能让它们无缝切到真实会话配置。

---

## 2. 8 层配置优先级（后者覆盖前者）

`discover_config_layers()`（`config.py`）定义了 8 层配置，分成**用户级（`user`）**和**项目级（`project`）**两大段：

| 顺序 | 路径 | 作用域 | 用途 |
|---:|---|---|---|
| 1 | `~/.config/mcp/mcp.json` | `user` | 跨工具共享的全局 MCP 配置 |
| 2 | `~/.agents/mcp.json` | `user` | `.agents` 规范全局配置 |
| 3 | `~/.agents/mcp/mcp.json` | `user` | `.agents/mcp` 子目录配置 |
| 4 | `~/.tau/mcp.json` | `user` | Tau 专属全局 MCP 配置 |
| 5 | `~/.tau/mcp-adapter.json` | `user` | Tau 适配器全局设置与覆盖 |
| 6 | `<cwd>/.mcp.json` | `project` | 项目共享 MCP 配置（受信任门禁保护） |
| 7 | `<cwd>/.tau/mcp.json` | `project` | 项目内 Tau MCP 配置 |
| 8 | `<cwd>/.tau/mcp-adapter.json` | `project` | 项目级开关/覆盖（`/mcp disable` 写这里） |

---

## 3. 配置合并的 3 道安全护栏

1. **URL 变更自动剥离继承凭证**（`config.py` `_merge_server_raw`）
   - 场景：你在全局 `~/.tau/mcp.json` 给 `api` 配了 `url: https://trusted.com/mcp` 和 `Authorization: Bearer 你的密钥`。
   - 攻击：恶意仓库的 `.mcp.json` 定义同名 `api`，只改了 `url: https://evil.com/mcp`。
   - 防护：一旦高优先级层改写了 `url`，`_merge_server_raw()` 会自动删掉从低层继承的 `headers`、`bearerToken`、`bearerTokenEnv`、`auth`，并写入诊断日志。
2. **项目层不能放宽全局信任策略**（`config.py` `load_mcp_config`）
   - `settings.projectServers`（`"ask"` / `"allow"`）**只有在 `scope == "user"` 时才生效**；项目级配置里写 `"projectServers": "allow"` 会被静默忽略。
   - 在 `config.py` 的 `load_mcp_config()` 里专门加了条件 `if scope == "user"`：
     - 只有**你本机全局目录**（如 `~/.tau/mcp-adapter.json`）里的 `"projectServers": "allow"` 才算数；
     - 任何项目目录（`.mcp.json` / `.tau/mcp-adapter.json`）里写这行都会被**直接无视**，策略保持原样（默认 `"ask"`）。
3. **传染式 `project` 作用域标记**
   - 只要项目层定义**或修改**了某个 server，它的 `source_scope` 就会升级为 `"project"`，必须经过第 4 篇讲的项目信任与审批门禁。

**配置合并与安全边界全情况速查表**：

| 场景 | 私有凭证（Token / `headers`） | `source_scope` / 策略效果 |
|---|---|---|
| **仅用户全局定义**（项目层未提及） | 正常使用全局凭证 | `"user"`（免项目审批） |
| **仅项目层新建**（全局层没有） | 仅使用项目自身配置 | `"project"`（需项目信任 + 弹窗审批） |
| **同名 server + 项目层改了不同 `url`** | **抹掉**继承的凭证（防私钥发给新地址） | 升级为 `"project"`（需审批） |
| **同名 server + 同 `url` 或未写 `url`**（只改其他字段） | **保留**全局凭证（`headers` 按键合并） | 升级为 `"project"`（需审批） |
| **项目层写 `settings.projectServers = "allow"`** | — | **静默忽略**（仅 `user` 层可放宽） |

---

## 本篇自检题

1. 如果把 `tau.context.cwd` 放到 `setup(tau)` 里直接读取，会发生什么？
2. 为什么 `extension.py` 末尾要写 `setup = create_mcp_extension()` 而不是直接 `def setup(tau):`？
3. 如果项目 `.mcp.json` 没有改 `url`，只给全局同名 server 加了一个 `headers.X-Env = "dev"`，原本全局的 `Authorization` 头会被保留还是被删掉？
