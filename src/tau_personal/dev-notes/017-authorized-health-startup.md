# 用户授权：空数据根与健康助手后台启动

## 计划与授权边界

用户明确要求修改新私有配置并启动健康助手，随后授权在其 work 目录创建数据根。先说明新根是空目录、不会改变采集器输出位置；再做最小配置变更、离线校验、后台启动与只读存活验证。真实运行产物和私有配置是本次用户明确授权的源码目录外例外；新增跟踪文档仍仅在 personal。

未读取真实健康记录、采集器 config/account/数据库、旧 Agent 历史或实际模型响应。前期仅检查采集器项目目录元数据（排除配置/用户记录目录），未发现符合布局的已有根；只读查看源码的 CLI 参数声明也未获得真实存储路径，没有越界读配置来猜。未运行、探测或启停采集器。

## 实际改动

- 用户授权新建 `<work>/watch-health-data/`，仅含空 users/、state/，权限 0700。这是一次明确授权的目录初始化，不是健康查询工具写源数据；之后工具仍只读。**采集器不会因此自动向这里写数据**。
- 复用已有的空 `~/health-workspace`，新状态根 `~/.tau-personal-health` 与源数据互不包含，旧 coding 状态不迁移/不读。
- 只修改忽略的 `tau-personal-coding.toml` 中 4 个 runtime 字段：cwd、data_dir、watch_data_root、system_prompt_file。健康人格指向仓库 prompts/health_agent.md。
- 原始配置只留临时 SHA256 校验元数据、不复制凭证；将新字段替换回原值后的整体字节哈希与修改前相同，证明 Token、Key、模型/资源等其他字节不变。校验临时文件已删除；私有配置 0600/Git-ignore 保持。用户原 skills_enabled 设置未擅自改动，新状态根也未安装旧 Skill。

## 启动与验证

- `PYTHONPATH=src uv run python -m tau_personal --config tau-personal-coding.toml --check-config`：离线通过。
- 启动前未发现本机旧模块/旧 console Bot 进程；没有停止用户进程。
- 用 uv 环境中的项目 Python 后台运行 `-m tau_personal --config <显式新配置> --allow-host-tools`，独立进程组，清除过时 VIRTUAL_ENV，PYTHONPATH 指向本仓库 src。
- PID **52706**；PID 记录 `~/.tau-personal-health/health-bot.pid`，输出 `health-bot.log`（0600）。没有配置开机自启或崩溃自动重启。
- 新 telegram.sqlite3 已建立：按 Application.start 的实际顺序，表示 getMe / webhook 轮询前置检查已通过，渠道库初始化成功。等待后进程仍存活，argv 匹配本次模块/配置，POSIX 进程锁确认被占用。
- 验证时原生 session 目录尚未建立，没有主动发起模型测试或健康查询；新源 users/state 仍为空。**这只证明启动阶段，不证明真实模型凭证/输出质量、长期 Telegram 稳定性或采集器正常。**用户后续发消息会按正常流程调用其配置的模型，可能产生费用。

## 后续操作

现在可通过 Telegram 与中文健康人格对话；数据查询暂时返回未找到状态/无数据。要查询真实腕表记录，用户还需明确已有真实数据根，或自行让采集器输出到新根（不在本次操作中更改采集器）。不要把空根启动成功说成真实健康数据已接通。

如需停止，仅在再次确认身份后对本次 Bot PID 发 SIGINT 并等待退出，不动采集器。重启仍用原模块/显式配置命令，避免同 Token 两个 poller；本记录的 PID 不是未来可盲目复用的身份凭据。
