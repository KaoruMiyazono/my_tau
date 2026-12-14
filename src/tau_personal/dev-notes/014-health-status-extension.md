# A：健康配置与只读状态扩展

## 计划与边界

先修订用户点名的交接文档，再用公共配置/ExtensionAPI 实现状态查询。只修改 personal；唯一目录外例外为用户明确授权的 [健康 Agent 交接稿](health-agent-handoff-prompt.md)（原位于根 `dev-notes/`），其原为未跟踪文件，本切片纳入提交。另一份未跟踪用户文档完全保留。没有读取真实采集数据/配置/凭证/数据库，没有运行采集器、调用模型或启停 Bot。

## 实现与取舍

- 新私有配置 `[runtime] watch_data_root/system_prompt_file` 可选，相对私有配置文件解析；任一存在即健康模式。prompt 文件本切片仅预留，C 再读正文。
- 健康模式公共 `allowed_tool_names` 只允许 watch_status/health_summary，A 当前只注册状态工具；原 coding 模式不变。状态存储与数据源必须互不包含，防止原生会话/日志落入只读源。
- 通过公共 extension_paths 显式装载仓库内 watch_tools.py，setup(register_tool(AgentTool))；不新增原生工具。**显式 extra_paths 与 extensions_enabled 对资源目录扫描的开关不同**：无需为加载这一个文件暗开用户/项目扩展目录。用户显式开启的其他可信扩展仍保留，仍有宿主权限；这不是 OS 沙箱。
- 数据根通过短期环境桥传入 setup，并在 setup 闭包中捕获。prepare 串行、退出/失败/取消恢复原环境；限定应用现有单事件循环，不支持跨线程并发装配。
- pathlib/json 只读固定状态文件；拒绝相对分量越界和子路径符号链接。只输出白名单状态、消息数、规范化 UTC 更新时间与距今分钟；不输出 error/stop_reason、MAC/topic/路径。不根据 PID 探测进程、更不发信号。
- 5 分钟以上标陈旧；未来时间提示时钟问题；状态文件不是进程存活证明。设备状态最多展示 512 条且明确超限，JSON 大于 2 MiB 不解析。非字典/坏 JSON、缺文件均友好处理，异步 execute 使用 to_thread，无原始 traceback。

## 交接规格更正

CodingSessionConfig 没有 custom_system_prompt_path，C 将读文件正文传 custom_system_prompt；custom 替换主段，append 是备选。摘要会进入模型服务与 Telegram，不能承诺健康数据不外传。源代码没有证明 step/calorie 是增量或其单位，B 只计算上报值之和，明确累计/重复上报会重复计数。

## 自查与验证

完整 staged diff 已逐项检查：仅 personal 加交接文档例外，核心/Telegram 通道零改动；没有实际个人路径、凭证或健康记录。合成树前后内容/mtime 不变，文件打开 guard 限制到状态 JSON 且模式只读；这不承诺 OS 不更新文件访问时间，也不是对抗恶意文件系统替换的沙箱。

- `PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests`：161 passed（新增 11）。
- `uv run mypy --strict --exclude '/tests/' src/tau_personal`：22 source files。
- personal Ruff/format、diff check 通过。
- 原生实际扩展加载、无额外模型调用、coding 工具过滤、多 Host 根捕获、环境串行与取消恢复均有离线测试。质量/费用/真实 Telegram 与腕表采集活性不在离线证明内。
