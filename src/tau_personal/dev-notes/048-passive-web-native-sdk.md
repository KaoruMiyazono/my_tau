# 048 — 被动 Web Native SDK

## 计划与范围

用户已授权把现有 Agent 接入服务器 Web 项目，首版仅用户触发的鉴权聊天/SSE、会话与取消、只读健康查询；不主动巡检、不动采集器。先本地最小实现与离线验收，再用 Git bundle 桥接；不推 GitHub、不重启线上服务。校内 Flash 小型合成联调另需准确接口/模型配置，不能猜 ID 或转用其他模型。

## 实现

- `Service(passive=True)` 保留既有单平台 DB / Dispatcher / 唯一 Worker / routed Native 所有权，不创建 TimerLoop/producer/审批。Worker 的 passive profile 拒绝后台事件、patrol、待运行 timer/approval；每个 HTTP 请求不参与批合并。既有默认路径保持原行为。
- `PassiveWeb` 是要求调用方先鉴权的 source-only SDK，不是 HTTP server。显式 logical owner + canonical workspace，仍用唯一 `telegram.sqlite3` / `telegram.lock`；零值 legacy compatibility namespace 不构成 Telegram 权限。每个 Web room 使用独立路由及精确 Native ID，沿用最大四个 settled Host LRU。
- 新 `HostSettings.web_read_tools` profile 禁止通用主机工具、外部扩展/skills/trust、always-on、自动 compaction/recall/蒸馏；只装配两个固定 Native 领域工具。SDK 当前拒绝任何 memory 配置。只读领域回调由 Web 项目提供，宿主 Python 仍有宿主权限，非 OS sandbox。
- public `MessageUpdateEvent` / `TextDeltaEvent` 可选回调传播真实文本增量，不转发 thinking/tool args/results；不改变 Native 的 prompt/history 所有权。每个活动视图 ≤128 排队片段 / 200000 字符，超限省略增量并使用持久化最终内容覆盖，不重新生成。
- 每个新意图独立 ingress key，原有 CAS/dedup。相同 key 显式读取原结果不调用模型；改 body 冲突，不自动换 key。缺失 / 任意 Native 文件名 / 外部 room 被拒绝。SDK 不承诺鉴权、分布式 exactly-once 或最终网络投递确认。
- Web Sender 不谎称浏览器确认：结果经显式 HTTP 读取，出站自动投递标为 uncertain，不自动重发。浏览器断开只移除增量视图；已受理执行继续，不自动再生成。
- 新健康读取默认无许可；只有**该次 accepted** 请求显式 `allow_health=True` 才加入当前 Worker request capability。模型文本/参数和重复入站不能升级许可；取消/非活动 Worker/关闭后拒绝；许可不跨重启恢复。现有 Native 历史不是新工具读取，仍随后续请求发往模型，Web 必须明确告知用户使用新会话隔离，不能宣称完整 DLP。
- SDK 实际消费 Source，并监督 Source/Worker/Sender；任一任务异常即关闭准入并进入共同 close，不自动重启；close 使用独立 tracked task / shield 等待完成，Source 失败释放锁。
- `cancel_passive_route` 只请求当前相同路由的 cooperative cancel；Worker 继续 drain/settle。该会话未开始的 pending 输入可取消，不影响其他 room、采集器或业务回滚。统一关闭先拒绝新入站、收尾 Native/线程，再撤销领域回调、关 DB、释放进程锁。

## Web 适配器

实现另在 `/Users/zhengzhiyong/Desktop/work/x21-web` 独立 Git 工作副本：FastAPI 独立 owner key / HTTPS-or-local-forward 检查、SSE、sessions/cancel、显式 UI 健康许可和引用许可、限定数据投影。没有把 FastAPI 依赖加进 Tau pyproject，没有复制 Native 对话协议。原 Web / 采集器 / campus credentials / 真实健康数据不作为离线测试输入。

## 离线验证

- 12 个新测试：真实 Native 文本流不含 thinking、固定工具 inventory、显式只读回调、默认无健康许可、dedup/body conflict、精确 room/Native restart restore、未知 room、断开不重建、两个 room 隔离、活动 Native 取消及队列取消、消费 Source 失败后的监督关闭/释放锁、关闭撤销。
- Native mypy 125；personal strict mypy 81；两个新增测试 strict mypy；Ruff check/format。
- 显式 personal tests 1113；UTC 全量 3360 passed / 2 Windows skips。
- Web HTTP/合成健康文件 10 tests（包括原测试及真实 OpenAI adapter + MockTransport 组装验证）；前端 TypeScript / Vite production build 通过。既有 ECharts moderate advisory 与大 chunk 警告不属于生产验收。
- 最终回归证据：`/tmp/my-tau-passive-w1-final-utc.log`。完整 staged/unstaged diff 审查后单独本地提交；不暂存、不读取原有 `dev-notes/bot-telegram-data-path.md`。

## 尚未发生

用户已指定私有 `tau-personal-coding.toml` 供读取 model key/base URL；仅在进程内解析，未输出 key、URL 或 Telegram 凭据，也不导出该 TOML。该文件当前默认 `glm-5.3-flash`，不是 DeepSeek Flash；待代理桥接后先查证准确 Flash ID，不擅自替换模型。本机 18080 当前未监听，已请用户在本人终端完成 SSH Master + loopback-only 转发。未发起真实模型调用，未读取真实健康数据或做其外发。未重启 Web/Bot/采集器，未改变系统路由/DNS，未开 Always-On 或推送。现有 SSH public-key bridge 不通过，须在用户终端完成 SSH 认证，不在聊天重传密码/OIDC callback。Git 源码包准备不代表服务器部署或生产、安全、隐私、医学验收。
