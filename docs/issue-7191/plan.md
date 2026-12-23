# Plan: Issue #7191

## 改动点

| 文件 | 改动 |
|------|------|
| `src/kernel/sha_snapshot.py` | 新增 `SNAPSHOT_PR_FIELD`、`ERROR_NO_ASSOCIATED_PR` / `ERROR_PR_BASE_MISSING` / `ERROR_VCS`，新增 `classify_base_sha_error()` 纯函数。 |
| `src/domains/runtime/engine/a2a_sha_authority.py` | `resolve_target_base_sha()` 新增 `associated_pr_number` 入参，命中写来源 PR 号；失败用分类函数归并原因码。`build_sha_authority_payload()` 传入 PR 号并映射 PR 查询异常为 `vcs_error`。`build_event_sha_echo()` 透传来源 PR。 |
| `src/domains/runtime/routes/webhook.py` | 解析出口传入 PR 号、返回 `target_base_sha_pr`；PR 查询异常归 `vcs_error`。 |
| `contracts/a2a_handoff.schema.json` | 增加 `target_base_sha_pr` 字段，更新原因码枚举说明。 |
| `tests/runtime/test_issue_7191_base_sha_reason.py` | 新增成功路径、三类原因码、快照复用/失配用例。 |

## 兼容性

- `target_base_sha_source` 取值不变，存量断言与消费方无需迁移。
- 底层 `repogit.resolve_branch_tip_sha()` 的既有错误码不变；仅在派发卡片解析
  出口归一，保持底层诊断粒度。
- `target_base_sha_unresolved` 布尔字段保留（契约与提示词依赖）；被替换的是
  笼统的失败占位，改为三个可判定原因码。

## 验证

- `python -m pytest tests/runtime/test_issue_7191_base_sha_reason.py`
- 回归：`tests/runtime/test_issue_5514_target_base_sha.py`、
  `test_issue_6609_base_sha_resolve.py`、`test_issue_6874_base_sha_source.py`、
  `test_issue_6771_no_pr_dispatch.py`。