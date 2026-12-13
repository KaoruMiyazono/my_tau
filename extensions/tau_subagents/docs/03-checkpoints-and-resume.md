# 第 3 篇：持久化检查点与跨重启安全恢复

> **对应源码**：[checkpoints.py](../checkpoints.py)（79 行）、[runs.py](../runs.py#L35-L48) & [runs.py](../runs.py#L79-L122)、[extension.py](../extension.py#L265-L293) & [extension.py](../extension.py#L349-L384)  
> **阅读时间**：约 7 分钟

---

## 1. 核心理念：从「检查点」恢复，而不是从「进程」恢复

第 2 篇解释了为什么 `tau_subagents` 不启动后台守护进程：退出或 `/reload` 时所有活跃子任务都会被干净取消。那如果任务跑了一半被中断、或者用户关掉终端明天再打开，怎么继续？

答案是 **Checkpoint + Resume**：
1. 后台任务启动前和结束后，把状态、输出和有界子会话历史存到 `~/.tau/subagent-runs/<identity>/<run_id>.json`。
2. 重启 Tau 后，用户先用 `/resume` 回到原父会话，再调用 `subagent_resume(id, message)`——**用新 ID 拉起一个新后台运行**，把原检查点里的历史灌进去继续跑。

---

## 2. `CheckpointStore` 的 6 道磁盘安全防线

别看 [checkpoints.py](../checkpoints.py) 只有 79 行，它几乎把本地持久化能踩的坑全堵死了：

```python
# checkpoints.py L32-L58（节选）
class CheckpointStore:
    def __init__(self, home: Path, session_id: str, cwd: Path) -> None:
        identity = sha256(f"{session_id}\0{cwd.resolve()}".encode()).hexdigest()
        self.directory = home / "subagent-runs" / identity

    def load(self, limit: int) -> list[Checkpoint]:
        ...
        for path in self.directory.glob("*.json"):
            if not RUN_ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
                continue
            ...
        for _, path in sorted(files, reverse=True)[:limit]:
            with path.open("rb") as file:
                raw = file.read(MAX_CHECKPOINT_BYTES + 1)
            if len(raw) > MAX_CHECKPOINT_BYTES:
                continue
            record = Checkpoint.model_validate_json(raw)
            if record.id == path.stem and len(record.history.encode()) <= MAX_HISTORY_BYTES:
                records.append(record)
```

逐条拆解这 6 道防线：
1. **父会话 + 目录双隔离**：用 `f"{session_id}\0{cwd.resolve()}"`（`\0` 分隔防字符串拼接碰撞）做 SHA-256 当子目录名。其他父会话即使猜中 32 位 hex `run_id`，根本查不到这个目录下的文件。
2. **目录权限 `0o700`**：因为 `history` 可能包含源码片段与工具读到的私密文件，`mkdir(mode=0o700)` 避免多用户机器上被同机其他用户读取。
3. **拒符号链接 + 防 OOM 截断读**：`path.is_symlink()` 直接跳过；`file.read(MAX_CHECKPOINT_BYTES + 1)` 最多只读 `2 MiB + 1` 字节，防恶意大文件打爆内存。
4. **严格 Schema + 文件名一致性**：`Checkpoint` 开启 `ConfigDict(extra="forbid", strict=True)`，且强制 `record.id == path.stem`，防止被人重命名文件伪造 ID。
5. **按修改时间取最新 `limit` 条再反转**：`sorted(files, reverse=True)[:limit]` 保证即使磁盘上残留超过 32 个文件，也只加载最新的 32 条，然后 `list(reversed(records))` 恢复按时间正序插入 `self._runs`。
6. **`mkstemp` + `flush` + `os.fsync` + `os.replace`**：先写同目录隐藏临时文件、强刷磁盘再原子替换，掉电也不会出现半截 JSON；`finally` 保证异常时清掉临时文件。

> **无 `session_id` 时的优雅降级**：见 [extension.py L229-L231](../extension.py#L229-L231)，如果父会话本身是无持久化 ID 的临时会话（`context.session_id is None`），`attach_store()` 什么都不做，`BackgroundRuns` 自动以纯内存模式运行。

---

## 3. 启动前预写 `interrupted` + 全批次原子回滚

看 [runs.py L35-L38](../runs.py#L35-L38) 和 [L109-L121](../runs.py#L109-L121)：

```python
def checkpoint(self) -> Checkpoint:
    status = self.status
    if status == "queued" or status == "running" or status == "stopping":
        status = "interrupted"
    return Checkpoint(...)
```

为什么要在 `asyncio.create_task()` **之前**先把这批任务的检查点写成 `"interrupted"`？

- **消灭幽灵 `running`**：只要进程在任务结束前崩了（`kill -9`、OOM、断电），重启加载磁盘文件时，看到的天然就是 `"interrupted"`，绝不会骗用户说“任务还在跑”，也不会在重启时擅自自动重跑烧钱。
- **失败全回滚**：批量派发 4 个后台任务时，如果第 3 个写盘报 `OSError`（磁盘满/权限错），`except` 块立刻把前 2 个刚写的检查点文件 `remove()` 掉并抛错——**一个协程也不启动**，保持“要么全启、要么全不启”的清晰语义。
- **终态覆写失败可观测**：任务跑完在 `_on_done()`（[runs.py L156-L160](../runs.py#L156-L160)）写终态检查点时，如果此时磁盘恰好满了，不会把已经拿到内存的结果弄丢，而是打标 `run.checkpoint_failed = True` 在摘要里诚实告知用户。

---

## 4. `subagent_resume`：信任防降级与双轨续跑

```mermaid
flowchart TD
    Req["subagent_resume(id, message?)"] --> C1{"① 原 run 处于非运行态?"}
    C1 -->|"running/queued"| Err1["拒绝: 须先 wait 或 stop"]
    C1 -->|"已结束/interrupted"| C2{"② previous.trusted 且当前 untrusted?"}
    C2 -->|"是 (信任降级)"| Err2["拒绝: 防止受信任上下文泄漏"]
    C2 -->|"否"| C3{"③ previous.history 非空?"}
    C3 -->|"是 (<=256 KiB JSONL)"| TrackA["轨道 A: 灌入新 InMemorySessionStorage 完整重放"]
    C3 -->|"否 (空或超限被清空)"| TrackB["轨道 B: 拼装 Previous task + Previous output 作为参考"]
    TrackA --> NewRun["分配全新 run_id (resumed_from=previous.id) 并入队"]
    TrackB --> NewRun
```

关键源码在 [extension.py L267-L292](../extension.py#L267-L292) 和 [L365-L383](../extension.py#L365-L383)：

1. **信任防降级**（`L368-L369`）：每个 `Run` 都记录启动时的 `trusted=context.project_trusted`。如果原运行是在受信任项目下执行的，而当前会话变成未信任状态，直接拒绝恢复——避免原本受信任的上下文通过检查点“偷渡”进未信任环境。
2. **使用当前角色配置，而非冻结旧提示词**（`L370-L373`）：恢复时重新从 `~/.tau/agents/` 读取 `previous.agent`；如果用户已经删掉或收紧了这个角色，恢复立即生效，不会沿用过时权限。
3. **256 KiB 历史边界与降级 Handoff**：
   - `run()` 的 `finally` 块把子会话全部条目用 Tau 原生 `entry_to_json_line` 序列化成 JSONL；若总字节超过 `256 KiB` 就直接置 `""`（绝不截断半行损坏 JSONL）。
   - 恢复时有完整 `history` 就走轨道 A 无损还原对话；若 `history` 为空（例如超限或尚未产生条目就中断），自动切到轨道 B 把 `previous.task_text` 和 `previous.output` 拼成参考上下文继续。
4. **不可变审计链**：恢复永远生成全新 `run_id`，通过 `resumed_from=previous.id` 串联谱系，保留原记录不被覆盖。

---

## 本篇自检

1. 为什么 `CheckpointStore` 序列化失败或超限时选择把 `record.history` 置为空字符串 `""`，而不是像 `output` 那样直接截断前 256 KiB？
2. 如果用户把 `previous` 运行中产生的检查点 JSON 文件复制到了另一个项目的目录哈希下，能否被加载？为什么？

> 下一篇：[04-workflows-fleet-and-testing.md](04-workflows-fleet-and-testing.md) — 看看多阶段声明式工作流、Fleet 侧栏与离线集成测试怎么写。
