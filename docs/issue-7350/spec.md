# Issue #7350 — REPO_FULL_NAME 注入错位回归修复

## 目标

修复 Agent 任务注入的 `REPO_FULL_NAME` 被错写成账号名/纯属主名（`grape_bot`、`XOcto` 等
22 种取值）的环境契约回归，恢复 #1660/#2935 的仓库身份口径。

## 范围

- 注入侧形态校验：`REPO_FULL_NAME` 剥 provider 前缀后必须形如 `owner/name`；非法取值
  拒绝注入并登记 `grape_repo_identity_invalid_total{source,provider}`。
- 派生侧降噪：`src/kernel/repo_key.py` 的 `derive_repo_identity` 回退告警按
  `(非法取值, repo_key)` 在窗口内只输出一条。
- 回归用例：`grape_bot` / `XOcto` 非法值、合法全名、provider 前缀、GitLab 子组。

## 不在范围

- #4087 的 `REPO_OWNER`/`REPO_NAME` 分支修复逻辑本身。
- `unified_user_mapping` 的账号存在性映射缺口（#6125/#6126）。

## 验收

- 注入侧不再下发非法 `REPO_FULL_NAME`；同一任务三元组等于 `repo_key` 剥前缀后的裸全名。
- `grape_repo_identity_invalid_total` 可按 `source`/`provider` 查询，计数与非法注入一致。
- 同 `(非法取值, repo_key)` 的回退 WARNING 每小时最多一条。