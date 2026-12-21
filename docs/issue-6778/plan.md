# Plan: Issue #6778 — 凭据 fail-fast 与交付重推

## 根因
- 工作区准备只写 askpass 脚本，不校验脚本/gitdir 是否实际可用；agent 完整执行后
  才在 push 阶段暴露，终态把成果留在 `worktree.bundle`。
- 推送失败落入通用执行失败归因，无法与实现失败/权限问题区分。
- 归档脏树只写日志，事件详情没有 dirty/untracked 证据。

## 方案
### M1 凭据 fail-fast
- `repogit.workspace_credential_channel` 判据取 push 实际消费的 `core.askpass`：读
  git 配置的 `core.askpass`，消费 `_configure_worktree_askpass` 的 readback 返回值
  并比对，再校验该脚本可执行、gitdir（`.git-session` 或 `.git`）存在；只看
  issue_dir 旁证脚本会放过 #6549 的 `could not read Username`。coding 任务在
  `ensure_issue_worktree` 完成凭据写入后立即校验，缺失记 `WORKTREE_STAGE_CREDENTIAL`
  + `error_code=CREDENTIAL_UNAVAILABLE` 并返回 None。
- `failure_info` 识别该错误码，输出 `phase=workspace`、`error_type=CredentialUnavailable`。

### M2 delivery 阶段
- 推送点在 `push_branch_with_baseline`/`guarded_push`/`repush_archived_bundle` 输出
  结构化 `error_code=DELIVERY_FAILED`。
- `failure_info` 以结构化码为准（英文 git 文案仅作兜底），输出 `phase=delivery` 与
  `error_type=DeliveryFailed`；四个收口入口（exit/cascade/finalize/exception）同口径，
  `classify_root_cause` 归独立 `delivery` 桶。凭据/权限标记不并入 delivery。

### M3 bundle repush
- `repogit.repush_archived_bundle`：取最近归档 bundle → 校验 → 在 base 内 fetch
  到临时 ref → 目标分支白名单（仅 `feat/*` 或归档/Issue 分支，拒绝 main/master/
  weekly-* 等基线）→ 分支租约 + PR 终态校验（`check_push_allowed` 同 `guarded_push`
  口径）→ 对比远端分支 tip（已推送=幂等；非 fast-forward=冲突）→ 推分支；
  `open_mr` 时按仓库基线开 MR；`dry_run` 只做判定不落地。
- 新增 `POST /api/issues/{id}/workspace/repush`，复用 reset/rebuild 的鉴权与
  `admin_action` 审计。

### M4 归档可见性
- patch 与 `worktree.bundle` 归档写盘后都记 `workspace_archive` 事件（含计数与路径），
  同时保持 WARN 日志。

## 风险
- 临时 ref 以 UUID 隔离并总是删除，避免并发 repush 互踩与 ref 残留。
- 非 fast-forward 显式失败，不强制推送覆盖远端历史。
- 目标分支白名单 + 租约 preflight 阻止把归档提交直推到受保护基线。
### M5 契约与门禁
- 新增对外端点走受控重定基 `scripts/regenerate_openapi.py --update-baseline`，
  同步 `contracts/openapi_baseline.json`、`help/api/openapi-baseline.json`、
  `src/api/frontend/shell/openapi.json`，并把 `issues_workspace_repush` 登记进
  `tests/api/test_openapi.py::EXPECTED_PUBLIC`。
- 新增回归套件登记进 `.github/workflows/worktree-archive-regression.yml`。
