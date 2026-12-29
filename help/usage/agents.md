# 4. DevOps Agent 详解

## VOD Agent — 收集需求、引导澄清并收敛为清晰目标

> **职责**：收集需求、引导澄清并收敛为清晰目标；接收用户需求（Issue 评论或直接输入），分析需求类型，路由到合适的下游 Agent。
>
> **触发方式**：GitCode Issue 创建/评论事件，或控制台手动输入
>
> **典型场景**：
> - 用户创建 Issue "优化前端UI样式" → VOD Agent 分析为开发类需求 → 路由到 Issue Agent
> - 用户创建 Issue "销毁云资源" → VOD Agent 分析为运维类需求 → 路由到 SRE Agent
> - 用户在评论区补充需求 → VOD Agent 重新分析并路由

## Issue Agent — 设计实现方案并拆解任务

> **职责**：设计实现方案并拆解任务；将 VOD Agent 分析后的需求细化为可执行的 Spec 文档，打标签、分配负责人，交办给 Coding/QA/SRE Agent。
>
> **输出**：Issue 评论中的 Spec 文档（含技术方案、文件清单、验收标准）

## Coding Agent — 编写代码、修改文件、运行构建与测试

> **职责**：编写代码、修改文件、运行构建与测试；根据 Spec 文档本地构建验证，自审查后提交 PR。
>
> **引擎**：opencode 或 hermes（在 Worker 上执行）
>
> **工作目录**：`<deploy-root>/<owner>/<repo>/issues/<n>/coding`（deploy root 归一见 src/config.py）
>
> **典型流程**：克隆仓库 → 阅读项目知识基线 → 按需求编码 → 构建+测试 → 代码自审查 → 推送分支 → 创建 PR

## QA Agent — 审查代码与交付物，核对验收标准

> **职责**：审查代码与交付物，核对验收标准；审查 Coding Agent 提交的 PR，检查代码质量、安全性、测试覆盖，给出 Approve/Request Changes 意见。
>
> **触发**：PR 创建事件自动触发，或 Coding Agent 完成后 A2A 交办

## SRE Agent — 构建部署、发布管理、回滚与故障排查

> **职责**：构建部署、发布管理、回滚与故障排查；云资源管理（创建/查询/销毁）、CI/CD 配置、部署执行。
>
> **能力**：华为云 ECS/VPC/EIP/安全组/RDS/OBS 管理，Terraform IaC，部署脚本执行
>
> **安全机制**：销毁类操作需用户在 Issue 评论区确认后才执行

## 定时任务（Autopilot）— 执行边界与技能选择

> **触发方式**：Cron 定时调度（控制台「自动化」页创建）
>
> **两种执行模式**：
> - **纯指令模式**（留空 Skill）：直接按「巡检指令」执行，**没有 git worktree**，不能
>   clone → 改文件 → commit → push → 建 PR；只具备 API 级写——发评论
>   （`git-repo issues comments create`）、打标签（`git-repo issues update`）、
>   关闭 Issue（`git-repo issues close`）、需求卡片评审去向
>   （`issues review-reject` / `issues review-pass`）。**不存在 `grape issues cancel` 命令**，
>   指令里写它会被静默跳过。
> - **技能模式**（选择技能）：按所选技能声明的工具与流程执行；选择具备 git workflow 的技能
>   时才可做提交/推送/建 PR。若定时任务要「提 evolution PR」，推荐只做巡检判定，把改文件/建 PR
>   通过 A2A 交办 Coding，或选择/绑定一个具备 git workflow 的仓库级技能。
>
> **技能候选**：技能选择器列出**当前仓库的仓库级技能（不限 agent_type）** + 通用技能
> （`agent_type` 为空或 `auto`）。`grape skills list --agent_type auto` 返回空是正常现象——
> 平台没有内置 `auto` 类型技能；`auto` 只是「通用技能」的一个兼容标签，**不等于纯指令模式**。
> 纯指令模式是「不选择任何技能」，与是否 `auto` 无关。
>
> **同段在途 PR 阻塞**：Coding 默认「同段恒 1 个在途 PR」，前序 PR 待 review 时会延后建 PR。
> 平台对超过 `GRAPE_SERIAL_PR_BLOCK_HOURS`（默认 4 小时）仍未合入/关闭的 PR 产生
> `serial_pr_blocked` 告警（含仓库、PR、阻塞时长），并对最长阻塞超过 24h/72h/7d 分别
> 按 warning/severe/critical 分级升级；开启 `GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT` 后超时
> 不再判阻塞（超时解除串行，后序 Issue 可先建 PR），也可调人工放行端点
> `POST /api/obs/alerts/serial-pr/release`（body: `repo` / `pr_number` / 可选 `reason`）
> 放行指定 PR，放行记录在 `GRAPE_SERIAL_PR_RELEASE_TTL_DAYS`（默认 30 天）内生效。
