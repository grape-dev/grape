# Plan: Issue #7637

## 落点
- `src/kernel/sha_snapshot.py`：新增 `ARTICLE_TARGET_BRANCH_ENV` /
  `TARGET_BASE_REF_ENV` 与 `inject_article_target_branch_env(env_extra, base_ref)`，
  仅当传入目标分支非空且 `ARTICLE_TARGET_BRANCH` 缺失/为空时补齐。
- `src/api/a2a_dispatch.py`：`apply_a2a_sha_authority` 写 `GRAPE_TARGET_BASE_REF` 时
  调用该 helper 同源写 `ARTICLE_TARGET_BRANCH`。
- `src/domains/runtime/pipeline/event_pipeline.py`：`_inject_issue_pr_env` 写
  `GRAPE_TARGET_BASE_REF` 时调用同一 helper；无事件目标分支时回退消费 env 中已有
  `GRAPE_TARGET_BASE_REF`。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 注入口径 | 复用同一取值点、同一 helper | 双写同源，不改下游既有读取约定 |
| 缺省行为 | 无目标分支不注入 | 保持原行为零回归 |
| 已有显式值 | 不覆盖 | 尊重场景显式配置，仅补齐缺口 |

## 测试
`tests/runtime/test_issue_7637_article_target_branch.py`：a2a sre 派发同源注入、
任务 env 同源注入、已有 `GRAPE_TARGET_BASE_REF` 回退补齐、无目标分支不注入、
显式值不被覆盖。
