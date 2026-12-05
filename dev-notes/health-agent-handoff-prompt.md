# 新需求：采集、存储、查询分析一体化健康 Agent

## 目标与本轮授权

本需求替代上一版“仅分析、禁止管理采集器”的产品定位。Agent 是完整应用：后台持续接收腕表数据、由既有采集器存储，LLM 按需查询和解释；**不是让 LLM 每秒触发采样**。

用户已授权先停止当前 Bot、重写本文档、开始改代码。Bot 已核实身份后用 SIGINT 正常关闭。**本轮开发不启动真实采集器、不重启 Bot、不读取真实账号/设备名单/健康记录/历史、不调用付费模型。**真实接入与启动另行确认。

全部实现、测试、示例、README、devnote 限于 src/tau_personal/；本文档是用户明确指定的目录外文档例外。不得改 Tau 核心、pyproject、根 tests 或采集器项目。保留其他未跟踪用户文件，不推送。

## 已核实的外部接口与约束

仅只读查看采集器 README、app.py 与 src 源码，不 import 或执行采集器：

- app.py 是标准库 Python CLI 入口，支持 `check --config 文件`、`run --config 文件`。check 只做本地检查，但**会在子进程内读取账号/名单**；只有实际获准启用采集后才能调用，不属于 personal 的普通 --check-config。
- check 成功输出 JSON：configuration_valid、devices、raw_enabled、output_directory。
- run 持续 MQTT 订阅、重连、JSON/CSV/SQLite 存储并写心跳；支持 SIGINT/SIGTERM 优雅停止；已有输出根锁。不要重新实现 MQTT 协议、解析或数据存储。
- CLI **没有输出目录覆盖参数**。用户须准备独立采集配置，其 output_directory 与 runtime.watch_data_root 相同。personal 不自动重写/复制配置或凭证、不猜路径。启动前通过已授权子进程 check 结果核对 canonical 根路径，不一致则拒绝启动。
- 当前阶段仅接收厂商健康上报，预检 raw_enabled 必须为 0，不主动开启 IMU/PPG。它不是腕表主动测量成功证明；设备在线/消息到达仍看真实状态。
- 既有采集器正常存储会写 raw.sqlite3、日志和 manifest。这属于明确启用的采集子进程行为；**LLM 查询工具和主应用不读取这些数据库、账号/名单、manifest 或原始日志**。原版“源目录零写入”只适用于两个查询工具，不能错误套用于采集服务。

## 组件与权责

```text
CLI 主应用（授权、进程锁、服务生命周期）
├── ManagedCollector：check → 校验 → run → 监督 → 优雅退出
│   └── 外部采集器子进程：MQTT → 本地存储/心跳
└── Telegram → 单 owner Worker → 原生 CodingSession
    └── ExtensionAPI 注册 watch_status / health_summary（仍只读）
```

不改 Tau CodingSession/Agent 的公共职责，不给模型 bash/write/edit 或任意进程控制工具。当前阶段不新增 Telegram 启停命令；应用启动/关闭管理采集服务，/cancel 只取消模型请求，不停止采集。LLM 空闲时采集照常进行。采集器异常退出使应用故障退出并清理，不后台自动重启/重放，不把故障伪装成继续实时采集。

## 配置与权限

新增可选 `[collector]`：enabled（默认 false）、entrypoint、config_file。路径相对 personal 私有 TOML 解析。enabled=true 时必须有显式 watch_data_root、有效入口/配置路径；Agent 状态目录与采集数据根互不包含。

- 普通 `--check-config` 仅检查 personal 结构、显式健康 Markdown 和路径元数据，不调用外部 CLI，不读采集配置/账号，不联网、不落盘。
- 真正启动采集必须同时 enabled=true 与显式 `--allow-collection`，并保留现有 --allow-host-tools。缺任一授权在启动客户机/子进程/建状态之前拒绝，不能静默变为只读助手。
- 只执行固定 argv 的可信入口：使用项目 Python、不走 shell，禁止把任意命令或凭证作为工具参数/argv。可信外部程序仍有宿主权限，不是 OS 沙箱。
- check stdout 有严格长度/时间界限，仅在内存验证规定字段，stderr 丢弃；不打印/转发原文。run stdout/stderr 不进入模型或 Telegram；采集器自身日志由其管理。
- 子进程内才使用用户另行授权的账号/名单；主应用不 import 采集器，不复制凭证。设备/参与者和 MQTT 账号须有合法授权。旧私有配置本轮不自动启用 collector。

## 生命周期安全

- 仅管理本应用实际创建并持有句柄的子进程，不按磁盘 PID 杀进程，不运行全局 stop 命令，不停止他人的采集器。
- 预检失败、根不一致、raw_enabled 非零、异常退出或取消均给固定中文诊断；不回显路径、账号、原始错误/输出。
- 子进程创建中的取消也必须收回句柄并清理；读 stdout 不可无限等待/增长。
- 正常退出/应用启动失败/取消时发送 SIGINT 等待自己拥有的进程；超过正常等待时间提示仍在等待，**不强杀、不释放应用锁后悄悄遗留采集进程**。不合作的子进程可能使关机等待延长，明示限制。
- POSIX 先实现；CLI SIGTERM 也走清理，采集器服务不依赖 LLM 请求任务。OS 强制杀父进程/断电不在优雅退出保证内；没有跨设备全局单采集器保证，避免另一个主机/不同输出根采集同设备。
- 运行中采集与查询共用根，不复制/迁移原始数据。空目录不是采集已接通，进程启动不是收到样本证明。

## 既有健康工具和人格

保留 watch_status 无参数、health_summary(date 必填、user_id 可选) 的 ExtensionAPI 注册与 CSV/JSON 合成数据测试，不改成原生工具；数据布局与现有 README 一致。

查询工具仍只读，不读凭证/config/raw.sqlite3，不探测或控制采集器 PID。心率/血氧/step 用 valid_fields=true；步数/卡路里按累计读数处理，显示最新有效值和接收时间，不逐条相加或拿最大值当最新。仅在至少两个有效时刻、未观察到回退/冲突时给首末读数差并注明假定计数连续；有回退/冲突/时间歧义或单点时不计算增量，不推断完整小时/真实日总量及未知累计周期。未知单位不猜测。缺失、读取失败、全无效不混淆。

system_prompt_file 由 personal 加载正文后传真实公共 custom_system_prompt，默认编码主段替换，原生日期/cwd/显式附加上下文仍存在。人格应称“采集与分析应用的对话层”：后台采集由显式启用的应用服务负责，不再笼统说本 Agent 不采集；没有运行证据时也不能说已采集。不得把 LLM 自己的两个只读工具权限与后台服务混为一谈。

不诊断/用药，不确定直说，紧急症状优先就医。当日查询先状态再汇总，多用户追问。原始记录本地存储不等于不外传：摘要/用户消息可能进入当前模型、Telegram、本地会话/日志。首次摘要查询知情提示只是模型指引，不是硬隐私同意协议；后台采集授权与摘要外发授权也不是同一件事。

## 切片与验收

每片先简短计划 → 最小实现 → 离线测试 → 完整 diff 自查 → personal devnote → 单独本地 commit。

1. R1：本文档、配置契约、固定安全诊断、显式关闭/启用前置条件与离线测试；记录旧 Bot 已正常停止。中间版本启用 collector 不能被静默忽略。
2. R2：受管理子进程、预检边界/根匹配/raw 禁用、正常/异常/取消/慢退出监督。只用临时合成 Python 子进程，不 import 或执行真实采集器。
3. R3：接入 CLI 应用生命周期/独立持续采集、SIGTERM、人格/README/示例、FakeProvider/Mock Telegram + 假采集器端到端，完整回归。

验收包括：默认行为兼容；缺许可零子进程/网络/状态写入；正确 argv/no shell；预检输出/时间限制；根不匹配/坏数据/非零退出/raw 启用拒绝；空闲持续采集、查询线程读新 CSV；用户请求取消不停止采集；应用故障/停止收回自己的子进程；其他进程不被触碰；日志/诊断无凭证/路径/原始输出；已有 200 个 personal 测试无回归，strict mypy/Ruff 和 UTC 全仓回归通过。

开发完成默认保持真实 Bot/采集器关闭。真实配置、输出根、账号/名单合法授权和服务启动另行由用户明确确认，不能把离线通过说成真实 MQTT/医疗/隐私生产验收。
