# Tau Subagents

参考 [nicobailon/pi-subagents](https://github.com/nicobailon/pi-subagents)，在 Tau 中用 Python 实现角色发现、前台派发和会话内后台任务。它不是 Pi 插件的 API 兼容移植。

## 运行

在 `my_tau` 仓库根目录（Tau 已配置可用模型）执行：

```bash
uv run tau -e extensions/tau_subagents
```

输入 `/subagents` 查看角色，或者直接问：

- “请用 `scout` 看看 `src/tau_coding/session.py` 的加载流程。”
- “并行请 `scout` 梳理入口，`oracle` 评估下面的设计，最后合并结论：……”

模型可以调用 `subagent_agents({})` 查角色；调用 `subagent` 时二选一：

```json
{"agent": "scout", "task": "从 README.md 开始，找出会话入口"}
```

```json
{"tasks": [{"agent": "reviewer", "task": "审查下面粘贴的改动：……"}, {"agent": "oracle", "task": "评估下面的替代方案：……"}]}
```

`scout` 用于勘察代码、`reviewer` 用于审查、`oracle` 用于独立判断。子会话没有父会话历史，派发时请把必要上下文和 diff 交给子代理。本批最多 4 个任务，同一个扩展实例最多同时运行 2 个。每个任务拿到运行名额后有 120 秒超时，结束后按输入顺序返回带状态的结果。

## 后台任务

在 TUI 里可以说：“请让 `scout` 在后台梳理会话加载流程，先把运行 ID 给我。”
`subagent` 默认仍为前台；传 `"async": true` 后立即返回每个子任务的运行 ID，不等结果：

```json
{"agent": "scout", "task": "梳理会话加载流程", "async": true}
```

| 工具 | 用法 |
|---|---|
| `subagent_status` | `{}` 查看后台任务列表，`{"id": "…"}` 查看单个状态。不返回正文。 |
| `subagent_wait` | `{"id": "…", "timeout_seconds": 30}` 等结果。`0` 只查询一次；等待超时或取消等待不会取消任务。 |
| `subagent_stop` | `{"id": "…"}` 取消任务并等待清理。 |
| `subagent_resume` | `{"id": "…", "message": "继续检查边界情况"}` 从非运行态的任务创建一个新的后台运行；`message` 可省略。 |

前后台共享 2 个运行名额。后台最多有 8 个排队或执行中的任务；每个父会话最多显示 32 条后台记录，满时优先淘汰较早的已结束记录。完成时 TUI 只提示状态，不自动触发模型回合。

### Fleet 面板

启用 Tau 侧栏后，`Subagents` 区域实时显示排队、运行和近期完成状态。`/subagent-runs` 列出完整 ID；`/subagent-runs <id>` 查看该任务的结果。没有侧栏也可以用命令或工具查询。

### 重启或重载后恢复

有会话 ID 的父会话会将后台任务检查点保存在 `~/.tau/subagent-runs/`（随 Tau home 变动），按父会话和工作目录隔离。子会话历史最多保存 256 KiB，可能包含任务和文件工具结果；不要把 Tau home 当成可共享目录。不带会话 ID 时，记录只留在内存。

退出、重载或切换会话时会取消未完成的后台任务；Tau 不会启动守护进程。用 Tau 的 `/resume` 重新打开原父会话，再用 `subagent_resume` 继续任务。恢复总是分配一个新 ID，使用当前角色和权限；有历史则恢复历史，没有则根据保存的任务和结果继续。异常退出时未结算的运行显示为 `interrupted`，不会自动重启。其他父会话无法通过猜测 ID 访问这些记录。`-p` 会在父任务结束后退出；如果同一轮需要结果，应使用前台模式或在退出前显式等待。

## 声明式工作流

`subagent_workflow` 按顺序执行阶段，同一阶段内的任务可以并行。后续阶段会收到前一阶段的有界摘要；任一任务失败或超时，当前阶段收齐结果后停止，不派发下一阶段。工作流在前台运行，不执行脚本，不生成可恢复的后台运行 ID。最多 4 个阶段、总共 8 个任务。

```json
{
  "stages": [
    {"tasks": [{"agent": "scout", "task": "梳理加载流程"}, {"agent": "reviewer", "task": "查看已有测试"}]},
    {"tasks": [{"agent": "oracle", "task": "结合前一阶段的发现，给出下一步建议"}]}
  ]
}
```

## 自定义用户角色

在 Tau home（默认 `~/.tau`）的 `agents/` 下添加 `*.md`。同名用户角色覆盖内置角色；项目目录中的角色暂不加载。

```markdown
---
name: test-scout
description: Locate tests for a feature.
tools: read
---
Find the most relevant tests and describe what they cover and what they miss.
```

Frontmatter 只支持 Tau 的单行键值语法。`tools` 省略时默认为 `read`，显式留空则不提供工具。这个版本不支持写文件、执行 shell、嵌套派发或项目角色加载。子会话沿用父会话的项目资源信任决定，禁用 skills 和文件系统扩展（因此也不执行父扩展的工具钩子）。工具白名单不是操作系统沙箱：Tau 的 `read` 可以读取当前用户有权限读取的文件，不限于项目目录。

子会话用父会话的 provider、model 和 thinking 设置重建模型连接；只支持能在不加载文件系统扩展的情况下初始化的模型。前台子会话历史仅驻留内存，最终结果随工具消息进入父会话；后台持久化行为见上文。

## 测试

```bash
TAU_OFFLINE=1 uv run pytest -q extensions/tau_subagents/tests
```

测试加载真实扩展和 `CodingSession`，使用假模型，不需要 API key。
