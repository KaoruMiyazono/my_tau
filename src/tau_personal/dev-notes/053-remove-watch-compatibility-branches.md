# 053 — 移除退役功能的运行时特判

- Telegram 未注册命令统一返回标准错误，不进入模型。TOML 的未知表和键统一由原有白名单拒绝，不再识别旧产品字段。
- 删除定时备注前缀拦截和仅为它加入的 `TimerStore` 取消接口。`daily brief`、`每日简报` 和其他备注遵循同一套通用模板、调度及执行规则。未执行的待办按当前规则处理，已终结的任务不恢复、不重跑。
- 恢复未完成本地请求时，仅 `/waiting` 保留相应专用诊断，记忆分支不变。Passive Web 保持独立实例绑定和零工具，仅更新相关注释和通用回归。README 描述当前 CodingSession Telegram Bot 及可选能力，不保留退役产品操作说明。
- 不改 Tau 核心、SQLite schema、原生会话 owner、审批/记忆/MCP 权限或 `memory/privacy.py`。grep 自查无腕表/健康业务特判；剩余命中仅为拒收回归、历史状态夹具和通用隐私测试。历史 devnotes 保留，未跟踪的 Gemini 交接稿未纳入提交。

## 离线验收

- `TZ=UTC PYTHONPATH=src uv run --offline --locked --extra mcp pytest -q tests src/tau_personal/tests extensions/tau_mcp/tests`：3290 passed / 2 skipped（Windows/PowerShell）。覆盖未知命令无模型调用、严格配置拒绝、两种简报备注从原生排程到模型执行及重启不重放。
- 个人目录与 MCP 的 Ruff、format、源码 strict mypy 及 diff 检查通过。包含测试的 strict mypy 仍有 1877 条既有诊断，与 `980ff9e` 对比无新增。

未访问真实配置、运行库、线上进程、真实模型或远程 MCP；未推送。
