# 授权真实启动：MQTT 采集与 Telegram 健康助手已接通

## 计划与授权

用户上一轮已授权准备真实专用采集配置并启动，021 因本地账号解析缺用户名/密码而阻塞；用户确认本机已填好后继续。先做真实本地 check、原始信号与根匹配检查，再启动后台应用并观察实际连接/收数。不额外发起付费模型测试，不显示凭证、服务器、MAC/人员名单或健康数值，不改外部采集器源码/原设置/账号/名单。

## 预检与配置

- 使用已准备的私有 `~/.tau-personal-health/collector-health-settings.json`，原账号和名单只被子进程读取，不复制。真实 check 退出 0：configuration_valid=true、90 个启用设备、raw_enabled=0，canonical 输出根与健康查询根一致。
- 启动前未发现旧 Bot/该项目 run 实例，应用锁与数据根采集锁均可用，磁盘可用空间高于源配置停止阈值。
- 只在 Git 忽略的 personal TOML 增加 collector.enabled/entrypoint/config_file 段。反向去掉该段后的整体 SHA256 与修改前相同，证明既有 Telegram/model/runtime/resources 字节未变；原采集 settings 与专用 JSON 的哈希也未改变。临时仅含校验哈希/日志偏移的元数据已删除，不保存凭证备份。
- private TOML、专用 JSON、Bot 日志/PID 文件均 0600；其他私有配置和运行数据不提交。查询根为前次用户授权创建的 `<work>/watch-health-data`，不迁移/删除既有数据。

## 实际启动与身份验证

以项目 Python 后台运行 `-B -m tau_personal --config <显式配置> --allow-host-tools --allow-collection`，PYTHONPATH 指向源码，移除过时 VIRTUAL_ENV，独立进程组。输出追加到私有 health-bot.log，PID 文件原子更新。

- Bot PID **61185**；其实际 run 子进程 PID **61189**。检查 OS 父子关系、入口/专用配置 argv 与状态记录 PID 一致，不以磁盘 PID 单独作身份依据。
- 应用与采集输出根的独占锁均被占用。新进程确实持有 telegram.sqlite3 的打开句柄；按 Application.start 的顺序，表示本次 Telegram getMe/webhook 前置检查与渠道初始化已通过，不是仅凭旧 DB 文件存在判断。
- 启动脚本最初的进程文字匹配曾把当前 shell 命令文本误判为 Bot，于创建进程前拒绝；收窄到 Python/uv 执行程序和前部模块 argv 后核实无实例，随后才实际启动一次。没有在不确定执行后重放模型/采集操作，没有停止外部进程。

## 实际数据证据（不是仅进程存活）

首次观察：90 个当前 run 设备状态记录，90 次已建立连接，80 subscribed、10 receiving，无结构化连接错误；收到 23 条 live 消息、0 retained、7 条 health 上报，生成 7 个健康 CSV。主进程心跳约 4.5 秒，状态 PID 匹配实际自有子进程。

第二次观察 UTC **2026-12-05 09:07:55**：90 个当前 run 设备均已有连接，累计 49 条 live 消息、16 条 health 上报，其中有效心率消息 8、有效血氧消息 8；健康 CSV 文件 16 个。独立 12 秒窗口中新增 14 条 live、5 条 health 上报，证明当时持续接收/落盘，而非只建了空目录或收到 retained 缓存。计数只是对应时刻快照，不是 90 个设备都有有效生理样本或长期稳定性保证。

只从进程/设备状态聚合计数，CSV 仅查文件元数据；未打开 CSV 数据行、raw.sqlite3、原始消息、manifest 或采集器日志，没有显示个体健康数值。记录原始消息/CSV/日志属于已授权采集器本身的存储行为，不是查询工具写数据。

## 验证限制与运行状态

本地配置、TCP/MQTT 订阅、真实 live/health 收数与文件出现已有证据；没有主动调用模型验证生成质量，没有通过这里查看旧会话/原始日志，也不把服务启动等同于医疗可靠性/端到端加密/隐私合规或长期稳定。采集器仍是既有非 TLS MQTT 实现，原始信号采集关闭；不要宣称已开启 IMU/PPG 或主动触发了腕表测量。

当前保持服务后台运行，无开机自启/崩溃自动重启配置。正常聊天可能按用户请求调用其配置模型并产生费用；/cancel 仅取消分析，不停止后台采集。以后停止须重新核实 Bot 身份，再对主进程 SIGINT/SIGTERM，由其收回自有子进程，不能盲目复用本记录 PID 或停止其他采集器。

本次跟踪变更仅本 note 与 README 的真实启动记录链接；保留其他未跟踪用户文档，未 push。
