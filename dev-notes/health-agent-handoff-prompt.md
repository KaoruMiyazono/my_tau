# 任务：把 tau_personal 改造成"腕表健康 agent"——工具走扩展，prompt 走配置，tau_coding 零改动

> 交接 prompt：把本文件全文交给执行开发的 agent。生成于 2026-12-04，
> 文件布局/列名已从采集器源码核实；**字段单位、步数/卡路里是否为累计值并未因此得到证明**。
> 修订：按当前 Tau 公共 API、真实隐私边界和只读健康模式执行，不为不存在的参数改核心。

## 两条架构铁律（先读，违反即返工）

**铁律一：一切工具能力只能走扩展注册。**
新工具必须用 tau_coding 扩展 API 的 `register_tool`（`AgentTool` 公共契约，见 `src/tau_agent/tools.py`）注册。
**禁止**修改或新增 `src/tau_coding/`、`src/tau_agent/` 中的任何原生工具、内部代码。
理由：tau_coding 是上游共用核心，个人领域逻辑塞进去 = 每次升级都是合并冲突 + 污染通用层；
扩展注册的工具与原生工具走同一契约，模型无感知，没有任何能力折扣。
（这个需求属于"外套"，不属于"皮肤"。）

**铁律二：一切 prompt / 人格定制只能走公共旋钮。**
允许的手段仅有：工作区 `AGENTS.md`（纯文案）、扩展 `add_prompt_guideline`（公共注册 API）、
`CodingSessionConfig.custom_system_prompt` / `append_system_prompt`（公共正文参数）。
**当前 CodingSessionConfig 没有 custom_system_prompt_path 参数。** `system_prompt_file` 是 personal 自己的配置字段，由 host 只读加载 UTF-8 Markdown，再把正文传入公共 custom_system_prompt；单测断言实际正文与来源配置路径，而非伪造核心参数。
**禁止**为改 prompt 触碰 `src/tau_coding/system_prompt.py` 的 `build_system_prompt` 或任何内部实现。
理由：prompt 的"内容"变更永远不该变成"机制"修改；换文案只是换一个 md 文件 + 一个装配参数。

**判定口诀：你要写的每一行代码都必须位于 `src/tau_personal/` 之内。
如果发现"这个需求不改 tau_coding 就实现不了"，停下，向用户汇报重新设计——
那说明方案错了，不是该动手的信号。**

例外：本交接文档本身由用户明确授权修订并纳入提交。除此以外，新增/修改代码、测试和 devnote 仍只能在 src/tau_personal/；其他未跟踪用户文档不读取/不纳入。

## 使命

让 tau_personal 能回答"今天心率怎么样""采集还在跑吗"这类问题，并以"日常健康助理"的人格对话。
三个切片：两个只读查询工具（扩展注册）+ 健康人格 prompt（配置注入）。

## 开工前必读（按顺序）

1. `src/tau_personal/AGENTS.md` —— 仓库红线，逐条遵守
2. `examples/extensions/permission_gate.py` —— 扩展入口约定：模块级 `setup(tau: ExtensionAPI)`
3. `src/tau_coding/extensions/api.py` 的 `register_tool`（约 1073 行）、`add_prompt_guideline`（约 1114 行）
4. `src/tau_agent/tools.py` 的 `AgentTool` / `AgentToolResult` 契约
5. `src/tau_personal/application/config.py`、`runtime/host.py` —— 配置与 CodingSessionConfig 组装方式
6. `src/tau_coding/system_prompt.py` —— 只读，了解 prompt 分层（custom 替换主段、append 追加），**不许修改**

## 两个目录的角色（不可越界）

- 本仓库根目录（my_tau）：唯一可写项目。新代码只进 `src/tau_personal/`，测试只进 `src/tau_personal/tests/`
- 用户指定的腕表采集器项目：**纯只读数据源**。禁止 import 它的任何模块、禁止读取它的 `config/`（含 MQTT 凭证）、禁止对它做任何写操作。工具只接收一个"数据根目录"路径

## 数据契约（已从采集器源码核实，照此实现，不要再猜）

```
{root}/users/{user_id}/{YYYY-MM-DD}/health/{HH}.csv   # 按本地小时分文件
{root}/users/{user_id}/{YYYY-MM-DD}/raw.sqlite3       # 本任务禁止访问
{root}/state/{user_id}.json                            # 每设备采集状态
{root}/state/process.json                              # 主进程心跳
```

health CSV 列 = `message_id,user_id,mac,verification,received_utc,received_local,run_id,topic,retained,dup,qos,device_time_raw,`
+ 19 个指标列（顺序）：`heart,spo2,step,calorie,battery,isWear,celsius,celsius_raw,systolic,diastolic,rri,hrv,stress,fatigue,stress_res,adj_ability,csq,band,net_mode`
+ `valid_fields`（JSON 字符串，标记 heart/spo2/step 是否有效）。

编码：统一 `utf-8-sig` 读（首写带 BOM、追加不带）。采集器可能运行中追加：容忍末尾残缺行，解析失败跳过。

state JSON 关键字段：`state,updated_utc,messages,connections,connection_attempts,error,error_type`。
process.json 关键字段：`state,heartbeat_utc,pid,enabled_users,stop_reason`。

## 切片 A：配置 + 扩展骨架 + `watch_status`

- `HostSettings` 新增可选 `watch_data_root`、`system_prompt_file`，从新方案显式私有配置的 `[runtime]` 同名字段读取，相对路径跟随现行 config.py；不改真实私有配置。
- 只要启用其中一个健康字段即进入健康模式，公共 `allowed_tool_names` **只允许 watch_status、health_summary**，禁用原生 read/write/edit/bash 等旁路。未配置健康字段时旧 coding 行为不变；这不是 OS 沙箱，可信扩展仍有宿主权限。
- host 在原生扩展加载期间临时设置 `TAU_PERSONAL_WATCH_DATA_ROOT`，setup 捕获该次根目录，加载结束/失败/取消后恢复原环境；同一事件循环的 prepare 必须串行，避免多 Host 串根。
- watch_tools.py 经公共 extension_paths 显式传入；使用原生扩展加载，不暗开用户/项目扩展目录。原生显式 extra_paths 可加载而无需把 include_resource_dirs 一并打开，保留用户现有外部扩展开关。
- 新建 `src/tau_personal/extensions/watch_tools.py`：模块级 `setup(tau: ExtensionAPI)`
- 工具 `watch_status`（无参数）：读 process.json + 各 state/{uid}.json，输出白名单状态、心跳距今分钟数、每设备 state/messages/最近更新；文件缺失时明确说“当前没有采集进程或尚无数据”。不输出 error/error_type/stop_reason 正文、MAC、topic、凭证或路径。
- 心跳只是状态证据，不用 PID 探测/发送信号；过期、未来时间、缺失/坏 JSON 都不能声称进程确定存活。数据根与 Agent 自己的状态目录必须互不包含，避免会话/日志写入只读源。

## 切片 B：`health_summary`

- 参数：`date`（必填，"YYYY-MM-DD"）、`user_id`（可选；缺省时若数据根下只有一个用户目录就用它，多个则列出让模型追问）
- 读 `users/{uid}/{date}/health/*.csv`（按小时排序）聚合输出：
  - 心率/血氧：有效样本数、min/avg/max（heart/spo2/step 只聚合 valid_fields 标记有效的行）
  - 步数/卡路里：**该日上报值之和**（step 只用 valid_fields.step=true 的行）。明确标注不是经协议核实的真实日总量；累计值/重复 MQTT 上报会重复计数，不擅自求差、重置或去重
  - 压力/HRV/体温/血压：avg 与 min/max
  - 电量：最后一条值 + 对应 received_local
  - 数据时间范围：最早与最晚 received_local
- 输出紧凑中文文本。heart 用次/分、spo2 用 %、step 用步、celsius 用 ℃、battery 用 %；calorie/HRV/stress/血压未核实的单位标为“原始上报单位”，不自行猜测/换算。无数据返回“该日期无采集数据”。
- 严格校验 ISO 日期和安全 user_id，拒绝越界/符号链接；只打开指定布局内 JSON 和小时 CSV，绝不访问 raw.sqlite3 或 config。数值须有限，valid_fields 仅接受 JSON true；坏/残缺行跳过并提示数据质量。扫描设合理上限，超限必须说明未生成全量汇总，不静默截断。

## 切片 C：健康人格 prompt（走配置，零 tau_coding 改动）

- 新文件 `src/tau_personal/prompts/health_agent.md`，文案必须包含：
  1. 身份：日常健康助理，数据来自腕表采集器，用中文对话
  2. 边界：不提供诊断与用药建议；紧急情况提示就医；不确定就说不确定
  3. 数据主权：原始文件只读本地，不主动上传原始文件；**工具摘要会进入当前模型上下文，远程模型服务可能收到，Telegram 也会收到回答**。不能承诺“不外传/绝对私密”；本地模型可减少第三方模型传输，但 Telegram 和本地会话记录仍需说明。调用前不隐藏这个边界
  4. 工具习惯：回答"今天状态"类问题先调 `watch_status` 确认采集正常，再调 `health_summary`
- host 只读加载显式 system_prompt_file（非空 UTF-8 Markdown），组装 CodingSessionConfig 时传 `custom_system_prompt=文件正文`；不传不存在的 custom_system_prompt_path。
- 单测：捕获 prepare_coding_session 配置，断言公共 custom_system_prompt 的正文正确、HostSettings 来源路径正确；坏文件友好拒绝。
- **注意**：custom 替换默认编码主段（不是抹掉原生日期/cwd/显式上下文等所有附加段），默认主段里的编码纪律不再自动提供，文案里的工具习惯必须自足。
  若后续实测工具调用行为变差，备选退路是改用 `append_system_prompt`（保留编码主段）；
  在 devnote 里记录这个取舍。
- devnote 附一份"健康工作区 AGENTS.md"建议草稿（用户后续自行放置，不在本任务内安装）

## 通用实现要求

- 工具内部：`pathlib` + `csv` + `json`，只读打开；聚合逻辑放纯函数（输入 Path、输出 str）；异步 execute 用 `asyncio.to_thread` 包文件读取
- 对数据目录零写入；未设置 `TAU_PERSONAL_WATCH_DATA_ROOT` 时工具返回友好中文提示；错误一律转一句中文说明，不打印 traceback
- `AgentTool.description` 用中文写清何时调用

## 工作流（严格遵守 src/tau_personal/AGENTS.md）

三个切片三个独立 commit，每切片：先给简短计划 → 最小实现 → 测试 → 完整 git diff 自查
（确认除本交接文档修订外，tau_personal 之外零改动）→ devnote 写入 src/tau_personal/dev-notes/。

## 测试（全部离线）

- `tmp_path` 造合成数据树：正常行、valid_fields 无效行、残缺末行、BOM 头、空目录、坏 JSON、多用户目录
- 断言：聚合数值正确；无数据/未配置/坏数据的文案；对数据目录零写入（前后 diff 为空）；
  扩展 setup 可被加载且注册了两个工具；切片 C 的参数传递正确
- 跑法：`PYTHONPATH=src uv run pytest src/tau_personal/tests`（必须显式路径，根 testpaths 仍是 tests）
- 既有全量测试无回归；新文件过 mypy strict 与 ruff

## 明确不做（越界即失败）

- **不以任何理由修改 `src/tau_coding/`、`src/tau_agent/`——包括为了加工具、为了改 prompt**
- 不做 run/stop/重启采集器的工具（agent 只有眼睛，没有手）
- 不访问 raw.sqlite3、不读采集器 config/account、不 import 采集器代码
- 不改 Telegram 通道行为

## 验收标准

1. 三个切片各自有 commit 与 devnote
2. `PYTHONPATH=src uv run pytest src/tau_personal/tests` 全绿
3. git diff 中除用户点名的本交接文档外，没有 tau_personal 目录外改动；tau_coding/tau_agent/tau_ai 全部零改动，Telegram 通道代码/行为不变
4. 离线端到端用 FakeProvider + 真实 CodingSession 验证人格正文和工具链；不要臆造 personal CLI 没有的 print 模式。真实 Telegram/模型验收仅在单独获授权后做，不能把离线通过当作真实模型/医疗可靠性证明。
5. 首次查询的隐私说明/追问属于人格指引，不是通道层硬拦截；不得宣称已实现或验证了强制隐私同意协议，已发出的用户消息仍可能进入模型。
