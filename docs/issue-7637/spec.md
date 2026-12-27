# Spec: Issue #7637 — 派发层同源注入 ARTICLE_TARGET_BRANCH

## 目标
派发 sre 任务时，目标分支以单一口径注入任务环境：派发卡片 `target_base_ref` 存在时，
在注入 `GRAPE_TARGET_BASE_REF` 的同一取值点同源补齐 `ARTICLE_TARGET_BRANCH`，使归档合并门
（article-sre `merge_gate.py` / `article_common.py`）读到非空目标分支。

## 现状
派发 sre 时 env 仅有 `GRAPE_TARGET_BASE_REF=main` / `GRAPE_TARGET_BASE_SHA`，而合并门只读
`ARTICLE_TARGET_BRANCH`，为空即返回 `target_branch_unset` / `needs_manual`，即使 PR 已合并
也无法进入归档发布。

## 范围
- 派发层事件 `_env_extra` 注入（`src/api/a2a_dispatch.py`）。
- 任务 env 组装注入（`src/domains/runtime/pipeline/event_pipeline.py` `_inject_issue_pr_env`）。
- 共享纯函数：`src/kernel/sha_snapshot.py` 的 `inject_article_target_branch_env`。
- 兜底回退（`merge_gate.target_branch()` 读取 `GRAPE_TARGET_BASE_REF`）位于
  `grape-skills` 仓库的 article-sre 脚本，本仓库不含该文件；本次在派发侧兜底消费
  已有 `GRAPE_TARGET_BASE_REF` 补齐 `ARTICLE_TARGET_BRANCH`。

## 验收
- 派发 sre 且 `target_base_ref=main` 时，env 同时含 `GRAPE_TARGET_BASE_REF=main`
  与 `ARTICLE_TARGET_BRANCH=main`。
- 无 `target_base_ref` 场景不注入 `ARTICLE_TARGET_BRANCH`，行为不变。
- 已有显式 `ARTICLE_TARGET_BRANCH` 不被覆盖。
- 新增同源注入与回退补齐用例，存量测试通过。
