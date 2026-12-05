# R2：有界预检与自有采集子进程监督

## 计划与实现

只实现外部 CLI 进程 owner，不接真实账号、不执行真实采集器。普通模型请求与采集无依赖；R3 再接应用生命周期。

- 项目解释器固定 `-B entrypoint check/run --config path` argv，禁 shell，禁止在外部源码目录写 __pycache__。主应用不 import 采集器、不打开其配置/凭证，只由实际获准执行的可信子进程读取。
- check stdout 预算 16 KiB（额外 1 字节探测），读取/退出期限 15 秒，分块到 EOF 后解析完整 JSON；stderr 丢弃。严格校验 configuration_valid=true、devices 为正整数且最多 10000、raw_enabled 为整数 0、canonical output_directory 等于查询根。不猜参数、不改配置、不返回原文。
- run stdout/stderr DEVNULL，不写入模型/Telegram；采集器自身日志仍由其负责。进程启动观察只说明尚未退出，不是 MQTT 认证/样本到达证明。
- create_subprocess_exec 取消期间仍 shield/drain 出句柄，再清理自己拥有的进程；不从磁盘 PID 发信号、不调用外部全局 stop。
- 失败/取消/关闭发送 SIGINT；重复取消也收回子进程后才传播取消。不做自动重启或强杀。正常等待 90 秒后固定提示，仍等待并保留上层应用锁，不悄悄遗留后启动替代进程。停止时持续丢弃预检管道余量，避免大输出造成 wait/pipe 死锁。
- POSIX 先实现。信号不合作会延长关机，OS 强杀/断电不在保证内。预检与 run 是两个进程，不是原子配置事务；操作者须停机修改入口、配置、账号与名单，不保证对抗恶意并发替换（宿主可信程序也不是沙箱）。

## 自查与验证

完整 staged diff 自查，仅 personal；真实服务保持关闭，私有配置未改，采集器源码/配置/原始数据库未读取或修改。测试子进程全部为临时自编脚本、无 socket 或采集器 import；只写临时合成数据。

- personal：224 passed（R2 新增 15）。strict mypy 26 source files；Ruff/format/diff check 通过。
- 真实假子进程持续生成 CSV，LLM 零请求，现有健康汇总可读取新上报；固定 argv 中空格/分号保持字面意义。
- 覆盖分块 JSON、坏 JSON/非零退出/大输出/预检超时、根不一致、raw 启用/错误类型、运行意外退出无重启、预检取消、run 启动取消、spawn 期间取消、慢退出和重复取消。
- 两个假进程并存，把 A 的磁盘 process.json PID 改成 B 后，关闭 A 不触碰 B，证明不信磁盘 PID；所有自有子进程均回收。

本片未接入真实 CLI 采集启动；R1 的中间版本 fail-closed 仍保留。实际部署/重新启动另行授权。
