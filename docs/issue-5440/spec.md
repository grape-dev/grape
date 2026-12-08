# Spec: Issue #5440 — worker 引擎基线阶段支持 SHA-256 对象格式仓库

> 目标分支（开发基线）：`weekly-mys` | Source: Issue 评论 Spec Document v2（comment id 206731461）

## Objective
worker 引擎基线阶段（裸镜像建立 → worktree → project-info 产出）支持 object format = SHA-256
的仓库，纳管不再必然失败；SHA-1 仓无回归。

## Scope In
- `src/domains/runtime/engine/repogit.py`：`ensure_repo_base` 按远端实际格式
  `git init --bare --object-format=<fmt>`；已有 base 格式不匹配时清理重建（复用 corrupt 自愈路径）；
  远端格式检出（`git ls-remote` oid 长度）+ fetch `mismatched algorithms` 兜底信号。
- `src/domains/runtime/onboarding.py`：纳管（onboarding）入口前置检出远端格式 + git>=2.29 校验，
  不满足则拦截并给出迁移指引；拦截原因/迁移指引随纳管创建结果（API/UI）回传。
- 基线链路 40 位假设识别点全量放宽到 SHA-1/SHA-256（7~64 位），并保留边界/短 SHA 语义：
  `a2a_sha_authority._SHA_RE`、`engine/node_artifacts`（commit 产物提取）、
  `engine/qa_verdict_dispatch_guard`（被审 head 文本提取）、`routes/runs`（commits 形状）、
  `issues_center`（生产发布候选 SHA 校验）。
- `src/domains/runtime/project_info/builder.py`：核验无 40 位硬编码，按实际格式寻址。

## Out of Scope
- 不改变 git 服务端行为，不提供 SHA-256 → SHA-1 转换（上游不支持）。
- 不做 SHA-256 之外的扩展算法。
- 不重构 repogit 既有镜像锁/看门狗机制。

## Acceptance Criteria
- [x] 纳管 SHA-256 仓基线成功产出 `project-graph.md` / `project-capabilities.md`（E2E 覆盖：
  `test_sha256_repo_baseline_produces_project_info`）
- [x] 对象寻址/校验按实际格式，不硬编码 40 位 SHA-1 长度
- [x] git<2.29 + SHA-256 远端时纳管前置拦截 + 迁移指引
- [x] 已有 SHA-256 仓无需重建即可纳管
- [x] SHA-1 仓纳管与基线行为不变
- [x] 现有相关测试通过 + 新增覆盖（格式检出/建仓/重建/正则/拦截）