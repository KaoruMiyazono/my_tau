# 第 1 篇：角色发现、只读防提权与前台并发派发

> **对应源码**：[agents.py](../agents.py)（88 行）、[extension.py](../extension.py#L33-L202) & [extension.py](../extension.py#L255-L347)  
> **阅读时间**：约 6 分钟

---

## 1. 这篇解决什么问题？

当你让主 Agent 并行做「查代码入口 + 审 diff + 评估设计方案」时，如果全塞在主对话里，上下文会迅速膨胀且互相干扰。`tau_subagents` 的第一层能力就是：**在当前进程内拉起若干干净的只读子 `CodingSession`，限流并行跑完后，按原顺序把结果作为工具输出交回父会话**。

---

## 2. 角色发现与只读防提权（`agents.py`）

内置了 3 个互补角色（[agents.py L20-L42](../agents.py#L20-L42)）：

| 角色 | 工具白名单 | 定位 |
|---|---|---|
| `scout` | `{"read"}` | 代码勘察：找入口、理数据流、报证据缺口 |
| `reviewer` | `{"read"}` | 代码审查：审 diff、找 Bug / 回归 / 测试缺口 |
| `oracle` | `frozenset()`（无工具） | 独立二意见：挑战假设、评估替代方案与权衡 |

用户可以在 `~/.tau/agents/*.md` 放自定义角色覆盖同名内置角色，但 `load_profiles()` 设了 **4 道防提权校验**（[agents.py L58-L78](../agents.py#L58-L78)）：

```python
tools = frozenset(part.strip() for part in metadata.get("tools", "read").split(","))
if tools == {""}:
    tools = frozenset()
if (
    not fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
    or not description
    or not body.strip()
    or not tools <= _READ_ONLY                         # ① 硬上限：不能出现 write/edit/bash
    or metadata.keys() - {"name", "description", "tools"}  # ② 拒绝未知 frontmatter 键
):
    warnings.append(f"{path.name}: invalid profile ...")
    continue
```

**两个容易忽略的细节**：
1. **省略 `tools:` vs 显式留空 `tools:`**：省略时默认给 `{"read"}`；写 `tools:` 留空时 `"".split(",")` 得到 `{""}`，被 `L61-L62` 转成空集 `frozenset()`，方便用户定义纯推理角色。
2. **为什么不读项目目录 `.tau/agents/*.md`？** 因为项目级 Markdown 角色尚未纳入 Tau 的受保护项目资源信任检测，直接加载会让恶意仓库悄悄注入自定义提示词；因此现阶段只认用户自己的 Tau home。

---

## 3. 整批前置校验（Fail-Fast）

[extension.py L69-L92](../extension.py#L69-L92) 的 `_parse_tasks()` 在启动任何子会话之前，把整批请求一次性检查完：

- 参数必须二选一：`{agent, task}` 或 `{tasks: [...]}`（1–4 条），不能混传。
- 每个 `agent` 必须在当前已加载的 `profiles` 里，`task` 非空且 `<= 12,000` 字符。
- **工程收益**：哪怕第 4 个任务写错了角色名，前 3 个也不会白白拉起模型烧 Token。

---

## 4. 如何零侵入构造隔离的子 `CodingSession`？

核心在 `_child_base()`（[extension.py L177-L201](../extension.py#L177-L201)）与 `run()`（[extension.py L255-L287](../extension.py#L255-L287)）：

```python
base = CodingSessionConfig(
    provider=None,                                 # ① 不共享父 provider 实例，独立重建连接
    provider_settings=load_provider_settings(paths),
    provider_name=context.provider_name,
    model=context.model,
    thinking_level_override=normalize_thinking_level(context.thinking_level),
    cwd=context.cwd,
    storage=InMemorySessionStorage(),              # ② 纯内存历史，不写父会话文件
    trust_override="approve" if context.project_trusted else "decline",  # ③ 继承父信任决定
    extensions_enabled=False,                      # ④ 禁用扩展：杜绝子代理再调 subagent 套娃
    project_extensions_enabled=False,
    skills_enabled=False,                          # ⑤ 禁用技能：保持最小系统提示词
    auto_compact_enabled=False,
)
```

每个子任务通过 `replace(base, storage=InMemorySessionStorage(), allowed_tool_names=profile.tools, custom_system_prompt=profile.prompt)` 派生出自己的配置。注意：**`storage` 必须在 `run()` 内为每个子任务单独 `new` 一个**，否则并行子任务会互相写进同一个内存存储对象！

---

## 5. 限流并行、取消轮询与保序聚合

```mermaid
sequenceDiagram
    participant Parent as "父工具调用 delegate()"
    participant TG as "asyncio.TaskGroup"
    participant Sem as "Semaphore(2)"
    participant Child as "_run_child (timeout=120s)"

    Parent->>TG: "① 一次性创建 1..4 个子 Task"
    TG->>Sem: "② 前 2 个立刻拿到名额，后 2 个排队"
    Sem->>Child: "③ 拿到名额后才启动 120s 超时计时"
    loop 每 0.1s 轮询取消信号
        Parent->>TG: "检查 signal.is_cancelled() -> 若取消则 cancel 全部 pending"
    end
    Child-->>Parent: "④ 各自 finally 中 await child.aclose()"
    Parent->>Parent: "⑤ zip(tasks, jobs) 按原请求顺序聚合输出"
```

值得细看的 4 个护栏：
1. **超时从拿到名额后才算**（`L261` → `L277`）：`async with asyncio.timeout(TASK_TIMEOUT):` 写在 `async with slots:` **里面**，避免排队的任务还没开始跑就被超时杀掉。
2. **用 `aclosing(prompt)` 排干异步生成器**（`L159-L164`）：取消或异常退出时保证 `child.prompt()` 生成器的清理逻辑被执行，紧接着 `finally: await child.aclose()` 关闭子会话资源。
3. **局部错误不炸整批**（`L279-L287`）：`TimeoutError`、`ProviderConfigError` 与其他 `Exception` 都在单任务内部捕获并转为 `("timeout" | "error", message)`，不向 `TaskGroup` 抛未捕获异常，避免一个子任务失败连带取消同批其他已快跑完的兄弟任务。
4. **保序返回 + 8K 截断**（`L168-L172`, `L312`）：最后用 `zip(tasks, jobs, strict=True)` 严格按请求下标拼装结果，且单子代理输出超过 `8,000` 字符自动截断并附 `[Child output truncated]`。

---

## 本篇自检

1. 为什么 `run()` 里必须为每个子任务重新 `storage = InMemorySessionStorage()`，而不能直接复用 `base.storage`？
2. 如果把 `async with asyncio.timeout(120):` 挪到 `async with slots:` 外面，一批派发 4 个各需 90 秒的任务会发生什么？

> 下一篇：[02-background-runs-and-ownership.md](02-background-runs-and-ownership.md) — 看看加上 `async: true` 之后，后台任务如何管理生命周期与避免 `wait` 误杀。
