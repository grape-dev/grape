# Issue #7347 待决策数值（pending-values）

登记来源：PR #4124 架构守护 3.0 审查（B2 / 待决策清单 1-3）——本 PR 引入的回落机制里有
三处数值没有可举证来源，按仓库约定先标 `<undecided: …>` 并在此登记，定案后回填代码注释
与本文件，同时移除占位标记。

## 待决策数值

- `_SEEN_MAX = 5000`（`src/kernel/pat_fallback_notice.py`，去重表硬上界）
  <undecided: 需要「同时在线的 用户×仓库 去重键」基数测量，才能把 5000 收敛为实测值>。
  它只决定极端情况下先淘汰谁（被淘汰的键可能在 TTL 内再提醒一次），不改变「TTL 内不重复」
  的语义，也不改变内存方向的正确性（恒定有界）。同仓可参考的建模方式：
  `src/kernel/chat_queue_metrics.py` 的上界由「窗口 × 吞吐预算」推导，并有断言核算内存预算。

- `GrapePatOauthFallbackFailing` 阈值 `5` 次 / `10m` 与 `for: 5m`（`deploy/alerts.yml`）
  <undecided: 需要一周回落失败率基线，序列产生后回填并写明测量来源>。
  当前 `severity: info`，只观测不进值班；口径已改为
  `grape_pat_403_oauth_fallback_request_total{outcome="failed"}`
  （每个逻辑请求至多 +1），不再受翻页放大影响。

- 回落额外一次上游往返的时延与配额影响（`retry_pat_scope_403` 的第二次请求）
  `INSUFFICIENT DATA TO VERIFY`：需要 403 触发率与回落重试的 p50/p95 实测才能定量。
  机制上这是固有成本——不改回落就无法救回，只能靠「先试 PAT 再回落」的次序消除；
  该次序变更会改变凭据解析优先级，需单独评审，不在本 PR 范围。

## 已定案口径（非数值，登记备查）

- attempt 与 logical request 分两层计数：`grape_pat_403_oauth_fallback_total` 按 HTTP 回落
  次数累加（诊断放大倍数），`grape_pat_403_oauth_fallback_request_total` 按令牌对象上每个
  outcome 至多累加一次（告警口径）。取舍写死在 `_record_fallback_metric` 的 docstring：
  「既有救回又有失败」的链在 ok / failed 各计一次，宁可多计，不可漏报失败。
- 回落判据依赖上游报文特征（`UN_KNOW` / `Unauthorized access` / 未授权 + 403）是本次实现的
  已知弱耦合：上游改文案时回落会静默失效，故新增 `outcome="unmatched"` 计数——403 + PAT +
  有备用令牌但报文不像匿名时记一次，用于把「判据漂移」变成可观测信号，不做自动重试。
