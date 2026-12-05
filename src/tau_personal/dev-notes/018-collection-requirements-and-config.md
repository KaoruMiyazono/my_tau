# R1：从只读助手修订为采集＋分析应用

## 用户授权与计划

用户明确要求先关闭当前 Bot，再重写需求并改代码。核实记录 PID 52706 的 argv 对应本模块/新私有配置后发送 SIGINT，确认 PID 消失，未强杀、未触碰采集器。此后保持真实 Bot/采集器关闭，不改真实私有配置，不读取账号/设备名单/健康记录/历史，不付费请求或推送。

先只读核对外部 README、app.py 和 collector 源码；并未 import/执行它。确认其有本地 check JSON、run 持续 MQTT 接收/重连/存储、输出根锁、信号退出；**无输出根覆盖参数**。check 本身会读取账号/名单，不能混入普通离线检查。既有 run 自带 SQLite/日志写入，因此“查询工具只读”和“后台采集写盘”必须分开。

## 实现

- 重写用户点名的根交接文档（唯一目录外跟踪文档例外）；修改 personal AGENTS 的当前产品定位，保留所有未撤销安全约束。
- Config 新增可选 collector，默认 None；[collector] enabled 默认 false，显式入口/配置相对 personal TOML 解析。启用须有 watch_data_root 和存在的入口/配置文件。仅看路径元数据，绝不读外部配置正文；字段错误固定安全诊断。
- CollectorSettings 仅生成固定 check/run argv，用项目解释器、不走 shell，不把凭证当参数；repr 不包含私有路径。
- 中间版本 enabled 不能被忽略后以只读助手偷偷启动，CLI 明确拒绝，后续 R3 替换为正式 --allow-collection 双重许可。
- R2 将做自有子进程监督；R3 接 CLI 生命周期/人格。模型两个查询工具仍只读，不用 LLM 轮询采集，不开放任意进程命令。

## 自查与验证

已完整审查实现/配置/测试 diff 与重写的交接正文：没有核心、采集器、Telegram 通道变更；未提交任何私有配置/凭证/真实记录，另一份未跟踪文档保留。

- personal：209 passed（新增 9，原 200 保留）。
- strict mypy：25 source files；Ruff/format/diff check 通过。
- 用读取 guard 证明 --check-config 只打开合成 personal TOML，不打开假采集配置、不执行子进程/联网/创建状态目录；覆盖缺字段、错误类型/路径、固定 argv、默认兼容与 enabled 中间版本 fail closed。

本轮开发不会自动重新启动服务；真实配置与账号/名单/输出根的授权接入另行确认。
