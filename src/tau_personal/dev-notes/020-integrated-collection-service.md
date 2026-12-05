# R3：采集与对话同级监督，应用真正具备持续采集能力

## 计划与完成内容

R1（96e15de）定义新需求/配置，R2（e5c04b1）实现进程 owner。本片把后台采集接入 CLI 应用生命周期，而不是注册成一个 LLM 反复调用的工具。真实旧 Bot 已按本轮授权正常关闭，本片不重新启动它、不启动真实采集器，不读真实配置/凭证/名单/健康记录/历史，不修改私有 TOML、不付费请求、不 push。

- main 与 SDK serve 都在客户机/子进程/状态创建前检查采集许可；enabled=true 需 --allow-collection，反过来有 flag 却无配置也拒绝，且 SDK 核对查询根。原 --allow-host-tools 保留。普通 --check-config 仍不执行外部预检；默认无 collector 的旧行为和测试兼容。
- run_with_collection 启动有界预检/采集，然后把 frontend 与 collector.wait 作为同级任务监督。模型不参与采样节奏，空闲可持续写盘；原 /cancel 只取消分析请求，不影响后台采集。
- 任一组件结束/失败则取消并 drain 另一组件，同时停止自有采集进程；frontend 正常返回也清理。清理收回句柄后才传播重复取消，CLI 应用锁直到收尾完成才释放。客户机/借用 Provider 最后关闭。
- 启用采集的 CLI 注册 SIGINT/SIGTERM 取消主服务，结束后恢复原 handler；两条都走同一个清理路径，避免正常 SIGTERM 直接绕开子进程收尾。SDK serve 自身不改进程信号处理，由嵌入调用者负责。
- 采集可以先于 Telegram 初始化完成；前端初始化失败会关闭刚启动的自有采集器。既有子进程内部 MQTT 重连仍由它负责，但意外退出不自动重新开进程。
- 人格改为“采集＋存储＋分析一体化应用的对话层”：不再笼统说本 Agent 不能采集，亦不将配置/空目录/进程存活当作样本到达；工具仍只有两个只读查询。采集许可与模型摘要外发许可分开，后台会保存原始消息和日志，不承诺不留记录或加密。
- README/示例说明专用采集配置、相对路径、根匹配、合法账号/设备授权、非 TLS MQTT 限制、生命周期与正常关机可能延长；没有新增 Telegram 控制命令、shell、任意进程工具，也没改原生 Tau。

## 核心取舍与未覆盖边界

这是“应用管理现有采集器”的复用，不是重写 MQTT 采集实现。外部入口/账号/名单是可信宿主资源，不是沙箱。check→run 不是原子事务，运行时须保持配置和名单稳定；只读工具不可推断完整去重或真实日总量。源目录锁也不代表跨主机或不同根的设备全局唯一。

关机 90 秒后如仍未确认，固定提示后继续等待，不强杀、不丢下进程后放锁重开。OS 强杀父进程、断电、恶意外部程序派生额外进程等，不在正常优雅退出保证内。run stdout/stderr 不进入诊断/模型，详细运行日志由采集器自己保管；主应用不自动读其日志或 SQLite。当前只接厂商健康结果，不开启 IMU/PPG，也不保证腕表正在主动测量。

## 自查与离线验证

完整 staged diff 审查：本片仅 personal 文件；全部新需求的目录外例外仍只有用户点名的交接文档（R1 更新）。核心、根 tests、pyproject、Telegram 通道和采集器源码/配置零修改。原有其他未跟踪用户文档保留。PID 52706 未重用/重启，未迁移现有私有数据。

```bash
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
# 235 passed：原 200 + R1 9 + R2 15 + R3 11
TZ=UTC PYTHONPATH=src uv run pytest -q tests src/tau_personal/tests
# 2482 passed, 2 skipped, 146.93s
uv run mypy
# 125 native source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
# 27 personal source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

两个跳过仍是原 Windows/PowerShell updater 测试。R3 覆盖 main/SDK 缺授权零子进程/客户机/状态写入、有 flag 无配置拒绝、SDK 根不一致拒绝；真实合成 Python 子进程在无模型请求时持续写 CSV，Mock Telegram + native CodingSession + FakeProvider 顺序查询新数据；真正活跃分析的 /cancel 不停采集；采集退出/前端身份初始化失败关闭双方/Provider；前端正常返回、重复取消收回子进程、慢退出期间应用锁仍占用并最终释放。

SIGTERM 测试捕获并调用实际注册回调，验证同一取消/清理路径和 handler 恢复；采集子进程则实际收到 SIGINT。异常退出改用合成控制文件触发，降低靠短时钟窗口造成的脆弱性。所有子进程都是临时自编假程序，无 socket/真实采集器 import；不把这些测试说成真实设备、MQTT、付费 GLM、医疗解释或隐私合规验收。

## 当前部署状态与下一步

真实 Bot 保持关闭，未实际启用新 collector 配置。接入仍需用户明确提供/授权使用可信入口和专用采集 JSON，保证 output_directory 与现有健康查询根一致，审阅账户/设备授权及 raw_enabled 全 false，再用双许可命令启动。不能把开发完成说成已经有真实采集数据。
