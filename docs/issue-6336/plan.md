# Plan: Issue #6336

## 技术路径
1. 新增 runtime 域表 `issue_external_sync`（迁移 202612070004，幂等 CREATE + 双索引 + post_check）。
2. `src/domains/runtime/issues_center.py` 新增补挂子系统：
   - `_allocate_preassigned_issue_number` / `_insert_external_sync_row`；
   - `_claim_external_sync_rows`（原子认领）/ `_sync_external_sync_row` / `_finish` / `_fail`；
   - `run_external_sync_tick`（2s 巡检核心）/ `retry_failed_issue_sync`（补偿）；
   - `get_external_sync_status`（detail 读侧）；
   - `_begin_external_sync_degrade`（请求周期降级：预分配号 + pending 行 + 调度）。
3. `create_task_via_issue` 的 `_reconcile_or_504`：外部建单超时且对账不到时，
   若启用异步补挂（`ISSUE_EXTERNAL_SYNC`，默认开）→ 降级返回 pending；否则保留 504。
4. `routes/issues.py`：detail 从补挂行透出 `external_sync`；预分配号未落 `issue` 台账时
   返回 pending 详情，补挂完成后按实际号一致读回。

## 关键决策
- 快速路径行为零变化（外部秒回仍走旧同步链），仅在外部建单超时分支降级，避免破坏
  既有 409/502/504 语义与已发布契约。
- 后台按标题权威查重后再建，webhook 先到时收敛同一张卡，不重复建单。
- 凭据不进补挂行，后台按 repo_key 现解析，避免敏感信息落库。
