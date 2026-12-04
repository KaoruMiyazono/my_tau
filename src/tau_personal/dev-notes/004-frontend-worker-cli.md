# S4 — 单 owner 前端、控制命令与显式 CLI

## 开始前计划

把已验证的 native host 与 Telegram/SQLite 接起来。只新增平台 admission、worker、授权、CLI/config/lock，不再新增 Agent runtime。授权必须早于 Host 创建；控制可用、失败不重跑、清理完成后再换会话。

## 完成

- `app.py`：getMe/webhook 检查后绑定独立渠道库，懒加载 Host；私聊、owner、非 bot、启动时间、消息 ID 严格校验。仅文本；自己的 Bot suffix；不开放任意 native/TUI slash 命令。
- `worker.py`：一 active + 8 pending；prompt/new/compact 同 FIFO。accepted/running 在执行前持久化。cancel 绕过队列；超时默认 180 秒，信号 + task cancel 后等待清理，不在本地操作未收尾时运行下一请求。
- 状态查询不调用模型，不打开闲置 native 会话；报告原生统计（含原生零值口径限制）、渠道发送/失败数。
- Sender 只消费 outbox，网络未知效果不重发/再生；429 有限调度不阻塞其他组；polling 的认证/权限/409 冲突停止，不无限重试。poll/sender/owner 互相监督，停止后 drain owned tasks。
- `config.py`：新显式 TOML，无 environment/旧配置合并，严格字段/类型、TLS URL 和预算。真实 Telegram ID 可超过 10 亿（单独上界），不会误按 token 容量上限拒绝。
- `__main__.py`：源码入口，无 entry-point/pyproject 修改；离线 check-config、host tools opt-in、POSIX 独占锁、umask 077；原始异常/traceback/配置路径/密钥不输出。
- 旧数据根标志、身份/owner/chat/cwd 绑定不同会拒绝；不迁移旧日志。固定 native session title 避免命名费用；默认阈值 auto compact 关闭。

## 验证

S4 新增 **22 项**，内部累计 **44 passed**（`-W error`）：未授权/旧消息/非文本不得触及 Host、prompt/native status/new/持久去重、未知投递不再生/重发、cancel 保留 FIFO、交互/未知命令拒绝、离线 CLI/secret-safe config、危险 URL/错误类型/旧配置键、POSIX 锁释放。

Ruff/format、生产源码 strict mypy（8 source files）和 diff 空白通过。CLI help 仅静态解析；没有真实模型/Telegram 连接，没有读取旧私有配置或管理实际进程。

## 限制与下一步

合作式超时不是 OS 硬终止；本机/native/受信 Extension 阻塞可能延长清理。当前 unexpected native 操作异常会 fail closed 停止 owner，不假设内存/磁盘仍一致。原生模型 error/length 则返回固定失败文本，不转发服务端错误正文。

S5 补实际四工具贯通、长历史压缩、取消/重启/存储故障与监督测试，再做全量回归；仍不能把离线成功称为生产部署验收。
