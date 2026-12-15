# Spec: Issue #5452 — 云沙箱工作目录物化与代码自取解耦

## Objective
建箱后编码任务工作目录 `/home/user/repo` 满足"可直接 clone"语义（空目录或已是 `.git` 工作树）；平台物化资产（`.project-info`/`.skills`/`.knowledge`）与代码检出路径解耦；提供幂等 repo ensure 入口并固化到 coding runbook。（本文 `/home/user/...` 均为沙箱箱内路径，非服务器内部路径。<!-- secrets-check: allow (沙箱箱内路径，与 asset_paths.py 部署契约一致，非服务器内部路径) -->）

## Scope
### In Scope
1. 资产物化解耦：`materializer/skill.py`、`materializer/knowledge.py` 物化目标从 repo 根迁至 `/home/user/.grape-assets/{skills,project-info,knowledge}`；`{{SKILL_DIR}}`/`{{PROJECT_INFO_DIR}}`/`{{KNOWLEDGE_DIR}}` 替换值与物化目标同源。<!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) -->
2. `cubesandbox.py` `configure_repo()`：资产目录定义同步；基于 `_is_repo_cloned()` 暴露幂等 `ensure_repo()`（空目录可就地 clone / 复用已克隆工作树并校验分支 / 可选主动 clone）。
3. 终端 cwd 与 `GRAPE_TASK_CWD`（=repo_dir）一致。
4. agent_logs 增加 bootstrap 耗时结构化字段（`bootstrap_ms` / `bootstrap_repo_state` / `bootstrap_repo_dir` / `bootstrap_asset_root`）。
5. coding runbook 固化取码标准流程，禁止 agent 搬移平台资产。

### Out of Scope
- #5398 的 PR 订阅 QA read-only 降级契约。
- 沙箱镜像/网络等基础设施改造。

## Acceptance Criteria
- [ ] AC1 `cd /home/user/repo && git clone <url> .` 一次成功，无需 `mv`/`rm` 平台目录。<!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) -->
- [ ] AC2 clone 后 `.skills`/`.project-info`（新资产路径）仍存在可读，三个占位符替换值正确。
- [ ] AC3 编码任务终端 cwd == `GRAPE_TASK_CWD`。
- [ ] AC4 连续 3 次样本日志可检索 bootstrap 耗时字段，且无 mv 平台资产操作。
- [ ] 所有现有测试通过；新增测试覆盖资产路径解耦与幂等 ensure。

## 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 资产位置 | repo 外 `/home/user/.grape-assets` | repo 内目录仍会阻止 `git clone .` | <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) --> |
| 取码方式 | 空目录保底 + 幂等 ensure | 空目录保证 agent 可直接 clone；ensure 提供复用/切分支能力 |
