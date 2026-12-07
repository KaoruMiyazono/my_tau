# 031 — Always-On V1 Step 4：原生工具与运行上下文

## 切片计划

从 `18af9ea` 继续：先读设计/本地约束/原生 Extension 文档与执行 API，最小实现三个工具、显式开关和运行上下文；临时库与 FakeProvider 测试、完整 diff 检查、笔记、独立本地提交。下一提交才做 Step 5 应用装配。

## 实现

- `runtime/alwayson_environment.py`：ContextVar 绑定应用 store/wake/clock/zone；另一 ContextVar 提供当前 run 的租约。没有环境变量放句柄，没有第二连接/线程/Agent runtime。
- `runtime/scheduling.py`：共用既有时区和发生点计算，验证完整 ISO 日期时间、未来/一年上限、重复参数、DST、字符预算与工作日顺延。
- `extensions/alwayson_tools.py`：普通 `setup(ExtensionAPI)`、三个顺序执行的 AgentTool，不开放 slash 命令透传。
- Host 显式 extra_paths 装配，开关默认 false；健康模式开启后工具白名单为两个只读健康工具加三个平台工具，仍无 bash/read/write/edit。
- Worker 在唯一 operation Task 内设置 run 上下文，执行结束/取消的 finally 使租约失效；复制了旧上下文的后台子任务也不能继续修改平台状态。

工具入口检查绑定有效、同一线程、租约有效、store 相同、run 仍 running；再检查取消 token。Host 开启功能却没 binding 时在创建原生状态前失败；扩展没有正确注册工具也拒绝采用。绑定不是 OS 沙箱，受信任扩展仍有宿主权限。

## 调度与幂等

`runtime.alwayson_enabled = false` 默认保留旧行为；可设 `alwayson_timezone`，建议明确 IANA 名称以保持 DST。示例文件仅新增关闭开关与说明，没有编辑真实配置。

- naive when 按规则时区解释，gap 不存在时刻拒绝，歧义默认第一次；带 offset 的 when 表示绝对时刻，再转换到规则时区，不由 offset 猜 IANA。
- 规则时区优先显式配置，否则沿用 TZ/本地软链/+08:00，落库保存解析后的明确名称/偏移。
- when 必须含 T 与时分，拒绝纯日期、过去时刻、非法日期及超出一年。上限是 UTC now 的下一个日历年同刻，2 月 29 日钳到次年 2 月 28 日，再核对周末顺延后的 due。
- weekdays 周末顺延周一；interval 严格整数 5–1440 分钟，默认 isolated；Watch patrol/腕表巡检同样默认 isolated，可显式指定 false。
- 备注与当前模板合成后须能装进 16000 字符边界，不让创建成功却永远无法执行的任务静默积累。
- 幂等键为 run_id + 工具调用 ID 的 SHA256；同一次调用再次处理返回既有 t 编号和状态，不重复建。不同调用 ID 仍可能代表不同任务，**不宣称意图去重或工具 exactly-once**。
- 平台工具最多建立 128 个 pending timer，超过时拒绝新建，不删除旧任务。
- 提交后才 wake；通知失败不会撤销已建任务，返回固定安全诊断并提示先查 waiting，不换新调用编号盲目重建。

list_waiting 复用元数据视图，不读 outbox 正文；cancel_waiting 复用乐观锁，不能撤回外部/未知投递或回滚已开始操作。备注预览是启发式脱敏，不是完整 DLP。

“不要未经授权建立巡检”是工具描述指导，不是逐任务硬确认。开启主动模式意味着未来模型费用和必要时 Telegram 通知，仍需操作者明确许可；没有默认提醒/巡检。

## 离线验证

新增 **22 项**，聚焦 0.28s：非法时间/类型/间隔/备注、DST gap、工作日/DST 顺延、默认/显式 mode、闰年上限、配置离线检查、真实 Extension 白名单、当前 run guard、调用幂等、ContextVar 恢复与子任务租约过期、FakeProvider 真正调用 schedule_task，以及无 binding 不创建状态。

```text
PYTHONPATH=src uv run pytest -q -W error src/tau_personal/tests
  478 passed (10.33s)
TZ=UTC PYTHONPATH=src uv run pytest -x -q tests src/tau_personal/tests
  2725 passed, 2 skipped (149.74s)
uv run mypy
  125 source files
uv run mypy --strict --exclude '/tests/' src/tau_personal
  36 source files
uv run ruff check src/tau_personal
uv run ruff format --check src/tau_personal
git diff --check
```

两项 skip 是原 Windows/PowerShell updater。只用临时会话/库和合成输入；没有真实健康/凭证/历史读取、网络/模型请求、服务启停或推送。测试不证明真实模型遵从、医疗质量或长期稳定性。

## 后续

本提交只完成 Step 4：Application 尚未供应 binding 或启用事件 ingress，故不要部署开启开关的中间版本。接着做 Step 5：应用/TimerLoop 生命周期、待办直查与取消、统一消息去重、积压/容量、关闭与端到端验证。源码入口/不进入原 wheel 的限制不变。
