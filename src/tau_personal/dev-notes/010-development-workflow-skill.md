# S10 — 开发工作流 Skill，复用 Tau 原生加载与展开

## 开始前计划

用户要求先做开发流 Skill，再做 `/session` 列表。本切片只完成可安装/可调用的原生 Markdown Skill，不造工作流 Agent。资源和新增代码继续只在 src/tau_personal；不读真实配置、不自动安装到本机资源、不重启服务。

## 实现

- resources/skills/development-workflow/SKILL.md：先读项目约定/真实调用链，保留用户工作；每步先规划、局部实现、行为/故障测试、完整 diff、自审、devnote；仅在已有 Git 授权下单独本地提交。禁止自动 push/部署、秘密提交、未知效果自动重跑。
- 使用标准 frontmatter/目录，不修改 native skills.py。模型索引、SkillInvocation 和 prompt 展开完全由 CodingSession 负责。
- application/resources.py 与 CLI `--install-development-skill`：显式离线安装到配置 data_dir/tau/skills。内容相同幂等，不同/符号链接拒绝；临时文件 + 无覆盖 hardlink 原子发布，保持 0600。未创建个人 Skill 注册表/解析器。
- 原生 TauResourcePaths 当前不能注入额外 skills_dirs，且其 cwd/trust helper 会重建原生对象；不靠 subclass/private 字段绕过。因此显式安装到原生发现目录是最小做法。
- `skills_enabled` 仍默认 false，不自动改私有配置。用户显式启用并重启后才加载；不因此启用项目资源/Extensions。
- Telegram 限定 `/skill:development-workflow 任务描述` 转成普通 prompt，在原 FIFO 内交给 native 展开；自己的 Bot suffix 支持，无参数或其他 skill 命令拒绝。未安装/未启用提前返回固定诊断，不调用生成模型也不故障停机。

## 验证

新增 **7 项**，内部累计 **107 passed**（`-W error`）：原生 load_skills 格式、安装幂等/不覆盖/符号链接拒绝、离线 CLI 不改配置、不隐式加载项目 AGENTS、真实 CodingSession 展开 SkillInvocation、禁用时拒绝与普通请求恢复、Telegram suffix/FIFO/去重。

personal strict mypy **16 source files**、Ruff/format/diff 通过。完整 native 联合回归随 S11 列表切片完成后再跑；不将模拟模型执行视为真实服务验证。

## 限制

安装操作仅在用户执行新 CLI flag 时发生，本次没有读/改真实私有配置或安装本机 Skill。资源指引不强制模型遵守，也不等于 sandbox/审批。已修改的同名 Skill 不自动升级；hardlink 不受支持的文件系统会明确失败，不用危险覆盖作降级。wheel 仍未改，使用源码入口。
