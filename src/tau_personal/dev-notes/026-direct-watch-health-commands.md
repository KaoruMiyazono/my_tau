# 无模型直查：/watch 与 /health

## 计划与边界

用户希望固定查询直接调用 watch/health 能力，不必经过 Agent；确认方案后要求开始实现。保留自然语言→CodingSession 路径，新增两个白名单 Telegram 命令，复用同一底层只读函数。全部变更在 personal，不动 Tau 核心、根 tests、打包、采集器或真实配置/数据。没有读真实凭证/历史/健康记录，没有联网/付费请求/服务启停，真实 Bot/采集继续保持关闭；其他未跟踪用户文档保留，不 push。

## 行为与实现

- `/watch` 无参数：本地采集状态；与 `/status` 的 Agent/平台状态分开。
- `/health YYYY-MM-DD [用户编号]`：严格真实 ASCII 日期、安全 UID、前导零保留；单用户可省 UID，多用户直接返回编号供下一条命令选择。自己的 Bot suffix 支持；坏参数/错误 suffix/未授权/数据根缺失不回落成模型请求。
- 身份/私聊/非 bot/启动时间校验仍在任何读取前执行。normal 与 direct 请求共用 ChannelStore claim/状态/outbox/offset，不复制平台去重/投递机制，不更改 schema。请求摘要 hash 仍不保存原始输入正文；结果照常保存在 outbox。
- Worker 复用两种互斥模式：只能有 Agent factory 或 query executor。Agent 模式仍独占唯一 CodingSession；query 模式没有 factory，准入拒绝 prompt/new/resume/compact，绝不创建第二套 Agent 环境。Job kind 扩展仅为渠道工作种类，原生 host Operation 和模型工具权限不变。
- 直查独立 1 active + 8 pending，不等候被模型阻塞的 Agent FIFO；共享发送积压阈值仍保护入站。两个队列都是单 owner，共享同步 SQLite 连接的事务不跨 await。不是任意并发或有界磁盘存储保证。
- runtime/direct_queries 直接调用与扩展共用的 watch_status/health_summary，通过 to_thread 读取；不需要 prepare/adopt/prompt、Native tool 调度或 Extension setup，不重复统计逻辑。数据限额/路径/有效标记/累计读数等均继承底层函数。
- 超时/关机/重复取消先 shield/drain 已开始的线程读取，再放行下一次或关闭 store；线程不可强杀，慢/不合作 I/O 可延长关闭，不假装 cancelled Task 表示已停止读取。取消/超时/数据错误有本地固定诊断，不暗示本条请求发生模型费用。
- /cancel 仍只取消 Agent 当前任务，不取消本地队列/后台采集；/status 显示两个队列。Query owner 也受应用监督，异常退出使应用停止清理；两个 owner 并行 drain 完后才关 DB。第二个 owner 启动失败也先收回第一个，避免 DB 已关但任务仍写。
- 去重、完成+final 入 outbox、纯文本分段、明确 429 的既有重试、未知投递不重发均沿用。结果丢失/投递失败不重查；重启未完成查询只恢复状态/固定说明，不重建队列或读取源数据。

## 模型上下文与隐私

直查指令与结果不进入原生会话、不改 current_session/短编号/标题/用量；即使原有模型回路正在执行也不追加消息。**无模型只针对本条直接命令**，别的自然语言请求仍可能计费；Bot 启动仍要求现有完整配置，但这些命令不请求/验证模型服务。

结果会发给 Telegram 并保存在渠道投递记录，不等于不外传/不留记录。后续含糊的“解释刚才那个”不会自动取得直查结果，用户需明确日期/UID 或提供必要内容，不能为了方便偷偷拼进 LLM。人格新增这条边界，也不允许已经进入 LLM 的聊天自称零模型调用。直接命令是用户明确的本地查询/Telegram 返回请求，不另造模型知情同意流程或推销隐私认证。

## 自查与离线验收

完整 staged diff 已分源代码/测试/文档逐项自查：仅 personal；无采集控制新命令、无任意工具透传、无真实路径/凭证/患者记录进入提交。README 更新命令示例、两队列/取消语义、隐私/上下文区别及本记录链接。源码入口与 wheel 不自动包含新包的既有限制不变。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
# 280 passed（原 253 + 新增 27）
TZ=UTC PYTHONPATH=src uv run pytest -q tests src/tau_personal/tests
# 2527 passed, 2 skipped, 137.43s
uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 28 personal source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

两个跳过仍为原 Windows/PowerShell updater 测试。新增覆盖：真实 Mock Telegram 接口、授权/后缀/严格参数、单/多用户/未配置、最新累计值与源文件不变、零 factory/Provider 调用与无原生历史/路由写入；已有阻塞模型时查询独立完成且原生消息不变；队列容量、积压拒绝、数据失败安全文案、投递不确定与重复不重查、完成/未完成跨重启去重；线程超时不并发遗留、关机/重复取消先 drain 再关闭 DB、/cancel 不取消直查、两模式互斥/错队列拒绝、Query owner 故障监督与第二 owner 启动失败清理。

测试仅临时合成数据、FakeProvider/MockTransport，不证明真实 Telegram 长期稳定、模型回答质量或医疗/隐私合规。本轮无需读实际会话/日志/采集配置，改完不自动启动 Bot/采集；用户后续授权启动后才可在 Telegram 使用新命令。
