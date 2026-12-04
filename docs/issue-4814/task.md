# Task — Issue #4814

- [x] T1 新增 `sandbox_capacity.py`（判定入口 + fail-open + B 派生 + 计数）
- [x] T2 `service.py` 接入容量闸（claim / claim_by_tag / _engine_claimable_now）
- [x] T3 拒绝原因 `sandbox_capacity` 并入 `_claim_reject_reason` + claim_metrics 枚举
- [x] T4 C：`_release_capacity_pinned_tasks` 定向任务超时回池，挂 reap 循环
- [x] T5 B：注册路径派生 `max_concurrent` + 存量 10min 校正
- [x] T6 D：provider 容量快照（dashboard + active-sandboxes 接口）
- [x] T7 单测：容量闸 / fail-open / 定向回池 / 限频与指标 / 非 cloud 回归
- [x] T8 全量验证：pytest + lint + check-arch
## QA Required 整改（review 轮，9aa3860d0 + 后续 delta）

- [x] R1 在途认领占位：`runtime.public` 新增 `cloud_sandbox_inflight_claims` /
      `cloud_sandboxes_capacity_count`（台账活性三态 + 本 provider 云引擎名下
      `dispatched/running` 且台账无行的占位；`exclude_task_ids` 供 worker 预检
      排除自身）。认领闸 / active-sandboxes / 容量快照统一该口径；双引擎同 poll
      的 `result=throttled` failed 复现窗口关闭（真 SQL 端到端用例覆盖）。
- [x] R2 `max_concurrent` 来源标记：`max_concurrent_source`（manual/derived）+
      `max_concurrent_base`（派生前基线）两列（迁移 202611280006）。manual 永不
      被自动改写；derived 取 `min(base, provider_max)`——provider 扩容后按基线
      回弹不放大既有配置；老库缺列降级为只向下收敛且不写来源列。
- [x] 方言收口（delta）：容量链 SQL 一律 `?`——SQLite 本地路由是裸 sqlite3 游标
      （`%s` 直接 OperationalError → 单库拓扑容量闸整体静默 fail-open）；此前测试
      用 `%s→?` 垫片掩盖了该分叉，现改真 SQL 直跑 + getsource 守卫锁契约。
      覆盖 `_cloud_sandbox_open_rows`/`_task_status_map`/`_ledger_task_ids`/
      `cloud_sandbox_inflight_claims`/mgmt `sandbox_provider_capacity_config`/
      `sandbox_provider_capacity_rows`。
- [x] 邻接回归修复（delta）：`test_issue_4453`（ac8 两例）与
      `test_provider_cross_domain_reads`（active-sandboxes 四例，其中三例自
      5ce01d1f 起即红、历轮 QA 均未跑该文件）按现行端点契约更新
      （`task_id` 形参、`sandbox_provider_capacity_config`/`capacity_count` seam、
      缺行 fail-open 不再回落 10）。
- 真机双引擎 E2E：需真 provider 环境建箱链路，单测已覆盖并发窗口语义 +
      台账落账交接；E2E 留待具备真机条件的部署环境执行并补记录。
