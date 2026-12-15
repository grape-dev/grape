# Issue #6125 待定数值登记（架构守卫 B2 口径）

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成"最终值"；改值前先补测量。

| 常量 | 位置 | 当前值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `_ATTRIBUTION_CACHE_MAX` | `src/domains/runtime/issues_center.py` | 4096（env `GRAPE_ATTRIBUTION_CACHE_MAX` 可覆盖） | `<undecided>` | 进程常驻内存增量 vs 登录名基数峰值的实测；未测前仅作防御性默认值 |
| `_ATTRIBUTION_NEG_TTL_SEC` | `src/domains/runtime/issues_center.py` | 60.0s | `<undecided>` | 生产 miss 分布 + 「映射登记到必须生效」的最长可接受时间（负缓存窗口直接决定新绑定多久生效） |
| `_ATTRIBUTION_POS_TTL_SEC` | `src/domains/runtime/issues_center.py` | 300.0s | `<undecided>` | hit 率与陈旧容忍度实测：正缓存窗口决定映射/绑定变更后旧 `user_id` 还会被复用多久 |
| `BATCH_LIMIT` | `src/domains/mgmt/user/attribution_pending.py` | 100 行/批 | `<undecided>` | 回填积压规模 × 单批 UPDATE 持锁时长的实测（批越大锁越久，批越小积压越久） |
| `MAX_REPOS_PER_CALL` | `src/domains/mgmt/user/attribution_pending.py` | 100 仓/次 | `<undecided>` | 「同一登录名跨仓 miss 数」的分布实测（防御值，未测前不得当容量结论） |
| `max_pages` | `src/domains/runtime/public/__init__.py`（`backfill_issue_user_id_by_login`） | 10 页 | `<undecided>` | 单次回填需覆盖的历史行规模实测（页数上限决定一次调用能追平多少积压） |
| `LIST_LIMIT_MAX`（运营列表分页上限） | `src/domains/mgmt/user/attribution_pending.py`、`src/domains/runtime/public/__init__.py` | 500 | `<undecided>` | 沿用仓内既有 `min(..., 500)` 基线，属防御性输入上限；缺单次回填/列表查询的 P95 与积压实测 |

## 说明

- 上述 TTL / 批大小 / 页数的**行为语义**已由 `docs/issue-6125/spec.md` 与 `plan.md` 定义（负缓存
  60s、正缓存 300s、100 行/批、10 页等），但「为什么是这些数字」尚无测量依据，故按 B2 口径
  登记为 `<undecided>`，而不是作为最终值。
- 待测量的统一出口：归因 miss/hit 率、映射变更到必须收敛的时间上界、回填积压规模与单批持锁时长。
  测量落点建议 `docs/issue-6125/measurements.md`（尚无）。
