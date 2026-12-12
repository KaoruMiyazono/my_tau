# 049 — 用户授权后的被动 Web 服务器部署

## 授权和计划

用户本轮明确授权 SSH 登录并开始部署。仅部署/切换 Web Agent 及其前端/Nginx Agent location；不改采集器、不启用主动任务、不做真实健康数据模型外发、不推 GitHub。先比对基线、隔离安装与合成联调，再备份/切换/验证；不覆写原始 Web 源码目录。

## 源码与运行位置

- Native runtime 源码：`89e6644`；Web runtime 源码：独立仓库 `c6c37b6`。
- 服务器版本目录：`/home/ubuntu/x21-agent-releases/r-89e6644-c6c37b6-b300fe95/`，含 `native/`、`web/`、独立 `venv/`、`static/`、部署/回滚记录。
- Git bundle SHA-256 验证后克隆；Native 是白名单源码快照，不含原仓库完整历史、私有 TOML、真实 DB/JSONL 或无关未跟踪笔记。前端在本地构建后上传，服务器没有安装 Node。
- 初始远端源码与 `e8bc3ea` 基线逐文件一致；原 `/home/ubuntu/x21-web` 源码、venv 和旧静态目录保留。
- 独立 venv 使用现有 Python 3.12.16。公网 PyPI 下载超时后，没有改全局网络或用模型代理下载包；从锁导出 requirements，经服务器原有 Tencent 镜像按锁内 hash 安装。Native core editable 安装；显式 PYTHONPATH 提供 source-only personal 包。

## 凭据与模型

- 用户授权的本地 TOML 仅提供 model key/base URL；未将 Telegram 凭据或整个 TOML 上传。未把任何密码、key、私有模型 URL 写入 Git/公告。
- 经 loopback iWAN 代理请求模型目录，确认准确 ID `deepseek-flash`，未调用默认的 GLM 或 `deepseek-flash-2`。
- model key 和独立 Web owner key 存在服务器用户私有目录，权限 0700/0600；独立 owner key 路径 `/home/ubuntu/.config/x21-agent/access-key`，不在聊天输出。不能把模型 API key 当作浏览器 Agent 凭据。
- 生产模型 client 单独使用 `http://127.0.0.1:18080`，无全局 proxy/TUN/DNS/default-route 修改。iWAN 依赖仍为已有的服务器 userspace proxy，本轮未新增其 boot 自动服务。

## 验证和切换

1. 隔离状态/工作区、健康配置使用不存在的 sentinel，`allow_health=False`。真实 Native + Web ASGI + 校内 Flash 返回 READY；计数 **1 次模型请求**，重复相同 key 不再生成；未授权 401、会话与取消通过。没有真实健康文件读取/外发。
2. 使用生产配置在 `127.0.0.1:18766` 启动短生命周期候选进程，只查 Agent health 和空会话列表，不调用模型；精确 SIGTERM/wait 后释放锁，再切换。
3. 备份 Nginx 与原 unit；仅给 `x21-web.service` 添加 `60-passive-agent.conf` drop-in，绑定新版本/私有 EnvironmentFile/PYTHONPATH、单 worker、loopback 和可信 proxy。原 unit 不覆写。stop timeout 设 240 秒，为 180 秒 Native deadline 与 cooperative drain 预留时间，不宣称绝对时限或回滚。
4. 新前端放在独立 `/var/www/x21-web-releases/<release>/`；Nginx root 切换至该目录，Agent location 保留 Host authority/port，覆盖 X-Forwarded-Proto 为自身 scheme；Basic auth/TLS/monitor locations 保留。`nginx -t` 后 reload。
5. 生产 Agent health 显示 enabled/passive/deepseek-flash；持 owner key 的 loopback session 查询成功且为空；未授权 chat 401；TLS edge 保留 Basic auth 401；静态文件 hash 一致、www-data 可读。没有为生产库再发送模型测试。
6. Web PID 从 414858 切换为 1342566；采集器 PID 始终为 376579，service active，未停止/重启/修改采集器。

## 回滚与边界

备份目录为版本目录下 `backups/`。恢复 `nginx.before.conf` 到原 Nginx site，移除本轮 Web drop-in，daemon-reload，检查 Nginx，再重启 Web/reload Nginx，即恢复原 Web/静态目录。不得删除 Agent DB/Native 历史、自动重跑未知请求或操作采集器。回滚前先停止新入站并给 Native 收尾留时间；不是业务回滚或零成本保证。

部署结果不等于完整生产/隐私/临床/安全验收。新健康读取仍需每请求许可；现有 Native 历史会随续聊发送，隔离须新会话。宿主 Python 不是 OS sandbox。既有 ECharts moderate advisory/大 chunk 警告仍记录于 Web 文档，本轮没有擅自大版本升级。

过程记录位于版本目录 `smoke-result.json`、`deployment-result.json`、`postdeploy-result.json`；本地 `/tmp/x21-active-deployment.json` 只含路径/版本/hash，不含凭据。代码层离线验收仍为 048 记录的 3360 passed / 2 skips，12 SDK focused、10 Web tests；本轮无运行时代码变更，文档单独本地提交。
