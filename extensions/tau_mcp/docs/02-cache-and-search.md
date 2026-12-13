# 第 2 篇：磁盘元数据缓存、哈希失效边界与离线搜索

> **对应源码**：[cache.py](../cache.py) · [search.py](../search.py)  
> **阅读目标**：理解为什么启动 20 个 MCP server 可以做到“0 网络连接、0 子进程”，同时还能离线搜工具、查参数、纠错拼写。

---

## 1. `mcp-cache.json` 到底缓存了什么？

每次任意 MCP server 成功连接并拉取目录后，会把一份快照写入 `~/.tau/mcp-cache.json`：

- `config_hash`：当前服务器身份配置的 SHA-256 哈希
- `cached_at`：缓存时间戳
- `instructions`：服务端握手阶段返回的使用说明
- `tools`：所有经过 `includeTools`/`excludeTools` 过滤后的工具（暴露名、原始名、描述、`input_schema`、`annotations`）
- `resources`：服务端暴露的资源列表（URI、名称、描述、`mime_type`）

下次启动 Tau 时，`setup(tau)` 同步读这个本地 JSON（毫秒级），就能立刻支持离线 `search`、`describe`、`server` 列表以及 `directTools` 提升。

---

## 2. `compute_server_hash()`：哪些字段该进哈希，哪些不该进？

看 [cache.py](../cache.py) 里的 `compute_server_hash()`：

- **纳入哈希（身份字段）**：`command`、`args`、`cwd`、`env`、`literal_env`、`url`、`transport`、`headers`、`tool_prefix`、`include_tools`、`exclude_tools`。只要其中任何一个变了，工具列表或连接目标可能就变了，旧缓存必须失效。
- **刻意排除（纯运行时调优字段）**：`lifecycle`、`idle_timeout_minutes`、`request_timeout_seconds`、`approve_tools`、`description`。你把超时从 10 分钟改成 30 分钟，或者从 `lazy` 改成 `keep-alive`，不会让缓存白白作废。

---

## 3. 多窗口并发写盘保护（Read-Merge-Atomic-Replace）

如果同时开了两个 Tau 终端窗口，窗口 A 刚连完 `github`、窗口 B 刚连完 `postgres`，直接覆盖写文件会把对方的数据冲掉。

`MetadataCache.save()` 做了三步保护：
1. **先读磁盘**：重新读一次磁盘上现有的 `mcp-cache.json`，拿到其他进程刚写入的 server 条目。
2. **合并内存**：只用当前进程的 `self._entries` 覆盖对应的 server 键，保留磁盘上其他 server。
3. **原子替换**：先写入同目录临时文件 `mcp-cache.json.<pid>.tmp`，再调用 `os.replace()` 原子改名覆盖目标文件，避免进程崩溃留下半截损坏 JSON。

---

## 4. 离线搜索、模糊匹配与拼错纠错（`search.py`）

当模型调用 `mcp({"search": "grep"})` 或 `mcp({"tool": "browser_take_screenshot"})` 时，全部基于内存缓存完成：

1. **加权词评分（`score_tool_match`）**：
   - 完整匹配工具名 `+120` > 完整命中 `searchKeywords` `+50` > 单词匹配工具名 `+60/+32` > 匹配 server 名 `+26/+16` > 匹配关键词 `+24/+14` > 匹配工具/server 描述 `+14/+8`。
   - 多个查询词全部命中时额外 `+25` 分，保证多词精准匹配排在最前。
2. **正则搜索（`regex=True`）**：限制查询最长 256 字符并捕获 `re.error`，防止非法正则导致崩溃。
3. **连字符/下划线归一化与 Top-3 纠错（`resolve_tool_name`）**：
   - 模型经常把 `take-screenshot` 记成 `take_screenshot`；`normalize_tool_token()` 统一转为小写下划线自动兜底匹配。
   - 实在找不到时，用 `difflib.SequenceMatcher` 计算相似度（阈值 `>= 0.45`），返回最接近的 3 个工具名，让模型在同一轮自我纠正。

---

## 本篇自检题

1. 如果你在 `cache.py` 里把 `idle_timeout_minutes` 也放进了 `compute_server_hash()`，会带来什么不必要的副作用？
2. 为什么 `save()` 写入临时文件时文件名带了 `os.getpid()`，而且临时文件必须和 `mcp-cache.json` 放在**同一个目录**下？
3. `mcp({"search": "..."})` 搜不到刚新增的 `lazy` 服务器工具时，提示里为什么会列出 `Uncached servers available via connect`？
