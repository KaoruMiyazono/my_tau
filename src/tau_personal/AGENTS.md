# tau_personal — CodingSession frontend

- 当前任务专属约束：全部新增实现、测试、配置示例、README、devnote 只能在本目录。不得改 Tau 其他目录、根 tests、pyproject 或上游文档。
- 每个切片先规划，再最小实现/离线测试/完整 diff 检查/写 devnote，最后单独本地提交。只在获授权时推送新分支。
- CodingSession 是 Agent 环境的唯一 owner。复用 public prepare/adopt、prompt、compact_detailed、SessionManager、context_usage/session_stats 和 ExtensionRuntime；不复制旧个人 session/compaction 协议，不触碰 session 私有字段。
- Telegram 只拥有授权、单 owner 调度、平台状态与投递。Durable 请求去重不等于工具 exactly-once。重启未知执行/投递不可自动重做。
- 无真实凭证/历史读取、无付费请求、无未经授权的服务启停。只用临时目录和 FakeProvider/MockTransport/合成采集子进程验证；不打印原始异常、Token、URL 或 traceback。本轮用户已授权停止旧 Bot；代码开发不等于启动真实采集器或重新启动 Bot。
- 当前产品定位是采集＋存储＋分析：复用显式授权的外部采集器子进程，不 import/改写采集器，不让 LLM 循环采样或拥有任意进程控制；两个健康查询工具仍只读。真实采集须独立许可，普通离线检查不读取采集器配置/账号。
- 默认独立状态与资源根，显式 headless trust，不隐式加载本机 Tau 配置。项目 Trust/宿主工具许可不是 OS 沙箱。
- 用 `PYTHONPATH=src uv run ...`；新测试在本目录 tests，显式执行，因为根 pytest testpaths 仍为 tests。wheel 打包不自动包含新包，这一限制必须保留在文档。
