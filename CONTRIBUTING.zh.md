# Grape 开源贡献指南（CONTRIBUTING）

[English](CONTRIBUTING.md) | **中文**

> Grape —— AI Native DevOps，把任意 Git 项目变成「AI 驱动、人把关」的自主开发工作流。
> 本文件定义协作、分支、发布与质量标准。**先读再提交，5 分钟即可上手。**

快速导航

| 你想做什么 | 看这里 |
|------------|--------|
| 第一个贡献（新手） | [新手路线](#16-新手路线good-first-issue) |
| 提 Bug / 建议 | [Issue 规范](#3-issue--讨论先行) |
| 开始写代码 | [分支模型](#2-分支模型) → [贡献流程](#4-贡献流程从-issue-到合入) |
| 提交信息怎么写 | [提交信息规范](#5-提交信息规范) |
| 测试怎么跑 | [质量要求](#7-代码质量要求) |
| 每天几点发版 | [每日构建与发版节奏](#9-每日构建与发版节奏) |
| 严重缺陷 | [严重缺陷通道](#10-严重缺陷通道) |
| 不写代码 | [不写代码也能贡献](#174-不写代码也能贡献) |

---

## 1. 工作流总览

```
外部 PR ──────────────▶ dev（开发主干，人和 Agent 都往这里提）
                        │
                        │ 每天 15:00 强刷
                        ▼
                    daily（日版本，固定分支名 + tag 区分版本）
                        │                    │
       每天 15:00 部署测试环境        每天 19:00 部署生产环境
                        │
                        │ 每天 15:00 强推（grape_bot）
                        ▼
                    main（稳定分支，对外唯一版本，不接受 PR）
                        │
                        │ 每天 15:00 同步 / 周二 09:00 拉周版本
                        ▼
              GitHub：main + dev（只保留这两条）
```

- **`dev` 是人机共同开发的主干**，也是唯一随时接受 PR 的分支。
- **`daily` 是日构建分支**：分支名固定，靠 **tag** 区分不同天的版本，回退时切 tag 即可。
- **`main` 是稳定分支**：只由 `grape_bot` 从 `daily` 强推合入，**不对外接受 PR**，供外部开发者取用最新可用版本。
- GitHub 侧只同步 `main` 与 `dev`；`dev` 在 GitHub 保留接受合入的能力。

## 2. 分支模型

### 2.1 分支一览（常驻分支）

| 分支 | 定位 | 生命周期 | 谁能改动 | 是否接受 PR |
|------|------|----------|----------|-------------|
| `main` | 稳定分支：对外发布版本，与「前一天验证过的最新 `daily`」一致 | 永久 | `grape_bot` 强推 | ❌ 不接受 PR |
| `dev` | 开发主干：人和 Agent 的日常开发分支 | 永久 | 维护者 + 贡献者 + Agent | ✅ 随时接受 PR |
| `daily` | 日版本构建分支：对应测试环境与生产环境 | 永久（名字固定） | 维护者 / `grape_bot` 强刷 | ⚠️ 原则上不收 PR，仅严重缺陷例外 |
| `grape_weekly-xx` | 周版本快照（GitHub `main` 上拉出的发布基线） | 每周 | 维护者 | ❌ 只读快照 |

### 2.2 临时工作分支（不是常驻分支）

`feat/xxx`、`fix/xxx` 这类分支**不是仓库的长期结构**，只存在于一次改动的生命周期内：从 `dev` 拉出 → 改完提 MR → 合入后立即删除。所以它们不出现在「常驻分支」的管理范围内，但**每个改动都必须经由它们提 MR**——`dev` / `daily` / `main` 都不允许直接 push。

| 前缀 | 用途 | 从哪拉 | MR 目标 |
|------|------|--------|---------|
| `feat/` | 新功能 | `dev` | `dev` |
| `fix/` | 一般缺陷修复（不影响正常使用） | `dev` | `dev` |
| `docs/` | 文档、示例 | `dev` | `dev` |
| `refactor/` | 不改变行为的重构 | `dev` | `dev` |
| `chore/` | 构建、依赖、工具链 | `dev` | `dev` |
| `hotfix/` | **严重缺陷**（影响开发者正常使用、线上不可用、数据损坏风险） | **`daily`** | **`daily`**，并回提 PR 到 `dev` |

- **命名**：`<前缀>/<issue 号>-<简短描述>`，小写 kebab-case，例：`feat/issue-37-repo-template`。
- **唯一例外是 `hotfix/`**：它是唯一直挂 `daily` 的临时分支；合入 `daily` 后**必须**把同一份改动回提 PR 到 `dev`，否则次日 `dev → daily` 的强刷会把修复覆盖掉。
- 合入后请删除远端分支，避免分支列表膨胀；历史通过 MR 与 tag 追溯即可。

### 2.3 核心规则

- **`main` 不接受 PR**：所有变更经 `daily` 汇入 `main`，由 `grape_bot` 每天定时强推，保证外部开发者拿到的永远是「前一天验证过的版本」。
- **`dev` 是唯一 PR 入口**：一般特性、文档、重构、常规缺陷修复，一律从 `dev` 拉分支、MR 回 `dev`。
- **`daily` 名字固定，版本靠 tag 区分**：例如 `daily-2026-12-01`、`daily-2026-12-02`；需要回退时直接按 tag 检出，不要依赖分支名区分版本。
- **一般 bug 修在 `dev`**：走常规 MR，随当天的 `daily` 构建进入测试与生产。
- **严重 bug 修在 `daily`**：影响开发者正常使用的缺陷，直接从 `daily` 拉 `hotfix/xxx` 修复并合入 `daily`，**同时向 `dev` 提交 PR 同步同一修复**，避免下次 `dev → daily` 刷新时把修复覆盖掉。
- 分支名用 `<前缀>/<issue 号>-<简短描述>`（小写 kebab-case），例：`feat/issue-37-repo-template`。

### 2.4 每日节奏

| 时点（北京时间） | 动作 |
|------------------|------|
| 每天 15:00 | `daily` 强推 → `main`；`main` 同步到 GitHub `main` |
| 每天 15:00 | `dev` 同步到 GitHub `dev`；从 `dev` 强刷 `daily`；`daily` 部署测试环境并开启场景用例测试 |
| 每天 19:00 | `daily` 部署到生产环境 |
| 每周二 09:00 | 从 GitHub `main` 拉 `grape_weekly-xx`，打 tag 并发布 Release Note |

> 时间点由 `grape_bot` 定时执行，节假日不停；如遇线上阻断，由维护者手动插队 hotfix（见 [§10](#10-严重缺陷通道)）。

## 3. Issue —— 讨论先行

**先提 Issue，确认方向再写代码**，避免白做。

- **Bug 报告**：写明「运行环境（OS/Python 版本）、复现步骤、期望 vs 实际、相关日志」。
- **功能建议**：描述「使用场景、预期行为、可选的实现思路」。建议尽量落到「哪一个 Skill / Agent / 模块」。
- 每个 Issue 会用到的标签建议：`bug`、`feature`、`good-first-issue`、`help-wanted`、`p3`（低优先级）、`p2`、`p1`（高）等。
- 写代码前，在 Issue 下认领或留言，避免与人撞车。

## 4. 贡献流程（从 Issue 到合入）

```
Issue 确认 → 认领 → 从 dev 拉分支 → 开发+提交 → 本地测试
   → 推远端 → 提 MR 到 dev → 审查（人 + QA Agent）→ CI 绿 → 合入 dev
   → 次日 15:00 随 daily 构建进入测试环境 → 19:00 上生产
```

1. **在 `dev` 上建分支**：
   ```bash
   git checkout dev
   git pull origin dev
   git checkout -b feat/issue-37-repo-template
   ```
2. **开发 + 提交**（规范见 [§5]）。
3. **本地质量自检**（命令见 [§7]），全部通过再提交。
4. **推送并提 MR**，目标分支选 **`dev`**，用 [§6] 模板写清楚：
   - 改动是什么、为什么、怎么测的、关联 Issue 号。
5. **等审查**：
   - 项目负责人（`MAINTAINER` 中的 owner，当前为 `@Jason7602`）或维护者 approve；
   - Grape 自身的 **QA Agent 会辅助审查**（自动跑测试、静态检查）——它是辅助，无法替代人工把关；
   - 有修改意见 → 在**同一分支**继续提交；**合入后不要再改原 MR**。
6. **CI 全绿 + 审查通过** → 由维护者 squash/merge 进 `dev`。
7. 合入后等当天的 `daily` 构建（15:00）进入测试环境，**贡献者建议在测试环境自测一轮**（验证清单见 [§8]）。

> 协作者与外部贡献者最大区别只是「建分支 vs fork」：外部贡献者 fork 后，MR 从 `你的用户名/fork分支` → `dev` 即可，流程一致。

## 5. 提交信息规范

提交信息采用 **Conventional Commits** + 关联 Issue + DCO 签署；**中英文均可**，与仓库全中文提交的既有实践保持一致：

```
<type>(<scope>): <subject>

<body 解释做了什么 / 为什么>
```

- type：`feat`、`fix`、`refactor`、`docs`、`chore`、`style`、`test`、`perf`、`security`。
- scope 可选（模块/后台），subject 简洁、动词开头；英文 subject 全部小写，中文 subject 与仓库既有术语一致。
- **关联 Issue**（推荐）：`fix(issue-37): fix template auth` 或 `fix(issue-37): 修复模板鉴权缺陷`。
- 一条提交只做一件事；不做「顺手改别处」。

```bash
# 用法举例
git commit -s -m "feat(skill): add xxx skill description

Closes #37"
```

- **签署者（DCO）**：每个提交尾部带 `Signed-off-by`：
  ```
  Signed-off-by: Your Name <your.email@example.com>
  ```
  （`git commit -s` 自动加，含义见 [§17]）。

正面 / 反面示例：

```
# 好
feat(skill): add xxx skill description
fix(issue-37): 修复模板鉴权缺陷
docs: 新增双语 README
```
```
# 不好
# "update stuff"、大提交混着 UI+DB+文档、没有 issue 引用、没有说明
```

> 注：本节曾要求「提交信息统一使用英文」，与仓库全中文提交的既有实践长期冲突；
> 依据 Issue #2547 QA 复审 Standards 硬违规项「修订文档」裁决，已将正文调整为中英文均可，
> 基线实践保持不变。

## 6. MR 描述模板

```markdown
## 关联 Issue
Closes #37

## 改动内容
- 简述……

## 测试情况
- [ ] 本地 pytest 全部通过（命令见 §7）
- [ ] 覆盖了新增/改动代码
- [ ] 合入 dev 后，在次日 daily 测试环境验证过

## 影响范围 / 风险
- 涉及的 Skill / Agent / 配置……
```

## 7. 代码质量要求

| 项 | 要求 |
|----|------|
| 单测 | 新增/改动必须有测试 | 
| 测试命令 | `python -m pytest tests/ -v`（默认跳过 `e2e_ui`、`integration`、`engine_real`，保证确定性；含 `e2e_ui` 场景用 `python -m pytest tests/ -m e2e_ui`） |
| 覆盖率 | `python -m pytest tests/ --cov`；当前门槛**行覆盖率 ≥ 70%**（`.coveragerc` `fail_under=70`，稳定后再上调） |
| 代码风格 | 与相邻代码一致；不引入未用依赖；不提交敏感信息（token/凭据一律走 `.env`/配置文件，已 gitignore） |
| 安全性 | 不弱化鉴权、不新增外部输入直接拼接 SQL/命令（留意 .env.example 与 configs 权限） |

### CI 实际覆盖范围

CI 在每次 push 与 PR 上触发 `.github/workflows/` 中的 5 个工作流（8 个 job），当前覆盖如下：

| 工作流 | 覆盖内容 |
|--------|----------|
| `lint.yml` | `make lint`（导入自检 / F821 / 顶层同名定义 / F811 / 异步阻塞等静态门禁）+ 指定回归用例与前端 `tests/js` 源断言 |
| `lock-regression.yml` | 锁、并发与租约相关固定用例集 |
| `windows-smoke.yml` | Windows 冒烟 / worker onboard / 安装注册窗口 + `linux-backend` 后端回归 |
| `worktree-archive-regression.yml` | worktree 重置归档、工作区守卫与凭据通道回归 |
| `inbox-mysql.yml` | 隔离 MySQL 8.0 服务下的收件箱与索引迁移契约用例 |

**说明**：全量单测（`python -m pytest tests/ -v`）、覆盖率门槛（`python -m pytest tests/ --cov`，`.coveragerc` `fail_under=70`）与构建产物校验目前由贡献者在本地执行，尚未接入 CI；分阶段接入方案与资源评估见 [CI 质量门禁接入计划](docs/ci-quality-gate-plan.md)。请勿将「CI 已跑全量覆盖率」作为合入前提表述。

## 8. 测试环境（基于 daily 分支）

- 每天 15:00 `daily` 从 `dev` 强刷后，**自动构建并部署到测试环境**，同时开启场景用例测试。
- 测试环境只跟 `daily`，**不跟特性分支**，保证测的是「明天要进 main 的那一份」。
- 验证清单（回归）：
  - [ ] 多 Agent 流水线跑通（VOD→Issue→Coding→QA→SRE）
  - [ ] 三大入口（GitCode Webhook / 飞书 / WebUI）各自关键路径
  - [ ] 本版本新增特性的端到端场景
  - [ ] 数据迁移/配置变更影响面（如有）

## 9. 每日构建与发版节奏

### 9.1 每天 15:00：构建与同步

1. **`daily` → `main`**：由 `grape_bot` 强推（`main` 内容与前一天验证过的最新 `daily` 一致），不经过 PR。
2. **`main` → GitHub `main`**：同步到 GitHub，作为外部开发者与周版本发布的唯一来源。
3. **`dev` → GitHub `dev`**：同步开发主干，保留 GitHub 侧接受 `dev` 合入的能力。
4. **`dev` → `daily`**：强刷日构建分支，并把 `daily` 部署到测试环境，开启场景用例测试。

### 9.2 每天 19:00：生产发布

- 将当天 `daily` 部署到生产环境；打 `daily-YYYY-MM-DD` tag 便于回退。

### 9.3 每周二 09:00：周版本与 Release Note

1. 从 **GitHub `main`** 拉出 `grape_weekly-xx`（xx = 周序号）。
2. 打 tag 并生成 `Release Note`（用 Grape `changelog-gen` Skill 或手写），关联本期收编的 Issue。
3. 归档：周版本分支可只保留在 GitHub，GitCode 侧以 tag 追溯即可。

### 9.4 预发布基线与发布快照

- 预发布 a/b 不入基线（默认写盘口拒绝）；rc 允许随演进线入基线（`formal_only` 通道拒绝一切预发布）。
- 冻结发布快照（`contracts/released/`，如 2.2.0.json / 2.3.0.json）只随正式转正落盘，不高于当时基线；水位以快照集内 `info.version` 最大值 + `src/api/contract_versioning.py::PRODUCTION_VERSION` 对账（单一事实源口径，见 §9.5）。

### 9.5 契约版本号策略

对外契约（`/openapi.json` 的 `info.version`）的版本号只有一个事实源：
`src/api/contract_versioning.py::CONTRACT_VERSION`。进程入口、契约聚合、健康探针、
部署脚本都不得自带一份版本字面量（`tests/api/test_contract_version_guard.py` 扫
`src/api/` 全包，命中即红）。

- **禁跳版**：新版本必须是现网发布快照（`help/api/openapi-baseline.json`）的合法递进，
  禁止出现「2.2.0 → 2.5.0」这类从未上过现网的跳版号——跳版号会让 CLI 收到一次伪升级提醒。
- **预发布后缀**：测试线契约必须带 `a`/`b`/`rc` 后缀（例 `2.3.0a1`），现网契约去掉后缀；
  CLI 靠后缀区分测试契约与现网契约，不带后缀即视为现网。
- **变更通知入口**：契约根 `x-changelog` 给出相对现网快照的 `added` / `removed` / `deprecated`，
  bump 版本与刷新基线 `help/api/openapi-baseline.json` 必须在同一次发布构建里完成。
- **测试契约通道**：预发布契约只在测试通道（域名按部署环境注入，见 `deploy/README.md`
  「契约版本与测试契约通道」节）可查，不得对现网用户发布。

判据与实现位置：`src/api/contract_versioning.py`（`check_successor` / `is_prerelease`）、
门禁 `tests/api/test_contract_version_guard.py`。

## 10. 严重缺陷通道

**先分级，再选通道**——只有当缺陷「影响到开发者正常使用」时才走 `daily`。

| 缺陷级别 | 修复落点 | 后续动作 |
|----------|----------|----------|
| 一般缺陷（不影响正常使用） | `dev` | 常规 PR → 随次日 `daily` 构建进入测试/生产 |
| 严重缺陷（阻断开发、线上不可用、数据损坏风险） | `daily` | 修复直接合入 `daily`；**同时提 PR 到 `dev`** 同步同一修复 |

```
严重缺陷：main ─(bot 强推)─ daily ◀── hotfix/xxx（从 daily 拉，直接修复）
                              ▲
                              └── 同一提交再向 dev 提 PR（保证下次强刷不被覆盖）
```

- 修在 `daily` 后，当天 19:00 的生产发布会带上该修复；如已到发布窗口之后，由维护者手动补发。
- **不要为了进 `main` 而向 `main` 提 PR**：`main` 不接受 PR，只能由 bot 从 `daily` 强推。
- 回提 `dev` 的 PR 必须与 `daily` 上的修复一致（同一份改动），避免 `dev → daily` 下次刷新时回退。

## 11. 权限、保护与自动化

### 11.1 默认职责清单

| 负责人 | 职责 |
|--------|------|
| 维护者（owner，见 MAINTAINER） | 审核/合并 MR、执行 daily 构建与生产发布、周版本发布、分支保护管理 |
| 贡献者 | 特性/一般修复开发（MR → `dev`）、严重缺陷可协助修 `daily` |
| `grape_bot` | 每天 15:00 强推 `daily → main`、同步 GitHub `main`/`dev`、强刷 `daily` |
| QA Agent（Grape） | 每个 MR 自动辅助审查：测试、静态检查、安全扫描 |

### 11.2 权限与保护

- `main`：**禁止任何 PR 与直推**，只有 `grape_bot` 可强推；开启分支保护。
- `dev`：接受 PR；要求审查（≥1 人 approve、MAINTAINER 对应模块 owner 可收尾）、CI 全绿后由维护者合并。
- `daily`：只允许维护者 / `grape_bot` 强刷与 hotfix 合入，不开放外部 PR。
- `feat/*` `fix/*` 等：贡献者自建自治，合入必须走 MR。

### 11.3 建议的自动化

- CI：MR push 触发 lint + 单测 + 覆盖率 + 构建；`daily` 构建后触发测试环境部署与场景用例。
- 定时任务（`grape_bot` / 定时流水线）：15:00 强推与同步、15:00 测试环境部署、19:00 生产部署、周二 09:00 周版本发布。
- 依赖更新机器人（如需）：禁用自动合并，人工 review DCO/语义后再合，避免周中突增失败。

## 12. 行为准则

我们采纳 [Contributor Covenant 2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/)（见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)）。要点：

- 友善、尊重、就事论事；禁止人身攻击、骚扰、歧视。
- 分歧用公开讨论 + 维护者裁定解决；合入争议由维护者拍板。
- 遇违反请私下联系维护者，避免公开对线。

## 13. 安全漏洞披露

**安全漏洞不要提公开 Issue**（会让所有人一起处于风险）：

- 通过 GitCode **站内私信**联系维护者（`MAINTAINER` 中的 owner），或按 `SECURITY.md` 指引提交。
- 说明：影响面、触发条件、复现、建议修复；**不公开 PoC**。
- 维护者会在不泄露信息的前提下评估、修复（随当天 `daily` 生产发布或下个周版本），并在版本说明中致谢。

## 14. 社区支持与沟通

- 主仓库：gitcode.com/grape-dev/grape ；Issue/讨论见仓库 Issue 区。
- 镜像：github.com/grape-dev/grape（只同步 `main` 与 `dev`）。
- 相关仓库：官方技能 `grape-dev/grape-skills`、项目模板 `grape-dev/grape-template`。
- 飞书群：接入 Grape 的组织在绑定群内直接反馈。

## 15. FAQ / 常见问题

- **我的 MR 应该提到哪个分支？** —— 一律提到 `dev`；`main` 不接受 PR。
- **为什么 `main` 不能提 PR？** —— `main` 是稳定分支，只由 `grape_bot` 每天 15:00 从 `daily` 强推，保证外部取到的都是验证过的版本。
- **严重 bug 怎么修？** —— 修在 `daily`（可直接合入），并**同时提一个 PR 到 `dev`** 同步同一改动。
- **一般 bug 修在哪？** —— `dev`，随次日 `daily` 构建进入测试与生产。
- **什么时候能看到我的改动上线？** —— 合入 `dev` 后，次日 15:00 进测试环境，19:00 进生产环境。
- **怎么回退某个版本？** —— `daily` 分支名固定，按 `daily-YYYY-MM-DD` tag 检出回退。
- **周版本在哪拿？** —— 每周二 09:00 从 GitHub `main` 拉 `grape_weekly-xx` 并发布 Release Note。
- **改了代码但 Issue 没认领？** —— 补在 MR 描述里，审查时统一定。
- **觉得被卡住了？** —— 在 Issue/MR 留言 @维护者，别单打独斗。

## 16. 新手路线（good first issue）

1. 在 Issue 区找带 `good-first-issue` 标签的任务（多为：文档、测试补齐、小工具、边界用例）。
2. 不摸代码也能贡献：见 [§17.4](#174-不写代码也能贡献)。
3. 从「小」开始：一个 docs/测试/工具类 MR 就足够建立协作手感。

## 17. 贡献者须知

### 17.1 签署者（DCO）

采用 **Developer Certificate of Origin（DCO）** 模式：每个提交 `Signed-off-by: <姓名> <邮箱>`（`git commit -s`），即表示你确认「这是你原创或你有权贡献、可按项目 License（MIT）分发」。维护者会校验 MR 中每个提交都有签署。

### 17.2 版权与许可

代码遵循本仓库 `LICENSE`（MIT）。贡献即同意按此许可分发。

### 17.3 一致性建议

- 新增文档建议中英双语或至少其中一种语言；术语与 README 一致（Skill / Agent / Pipeline 等）。
- 仓库设计文档见 `docs/`（设计文档命名 `xxx-design.md`），改动大模块前先读对应设计文档。

### 17.4 不写代码也能贡献

- **文档**：改进 README、补充 / 修正设计文档与注释。
- **Skills**：向 `grape-dev/grape-skills` 贡献新 Skill（`skills/<agent_type>/<skill>/`，Markdown 即可，无需改后端）—— 这是本项目的「低门槛高价值」方向。
- **项目模板**：为 `configs/project-templates.json` 补一键可创建的模板。
- **Bug 报告**：清晰复现 + 日志（见 §3）。
- **测试用例**：补覆盖边界场景的用例（提升覆盖率即是直接贡献）。
- **社区**：回答问题、写教程、维护非代码资产。

---

有问题：开 Issue 或在飞书群直接问。期待你的贡献，欢迎成为 Grape 贡献者。