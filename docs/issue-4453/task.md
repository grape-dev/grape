# Issue #4453 任务拆解

按四批顺序落地。批次内部依赖：W6 依赖 W1；S-C4 依赖 S-C3；S-C7 依赖 S-C4 的 409 契约。

## 第 1 批：吊销死锁（不依赖账本，最先落）

| # | 位置 | 改动 | 验收 |
|---|---|---|---|
| W7/C1 | `engine/cloud_worker.py` egress 分支 | shield 上报 killed + 回带 sandbox_id | AC2 |
| S-C2 | `runtime/public/__init__.py::cloud_sandboxes_active_count` | 换活性三态判据 | AC3/4/5/8 |
| S-C3 | `runtime/public/__init__.py::reconcile_stale_cloud_sandboxes` | 僵尸行置 stale，先 SELECT 再 UPDATE | AC3/9 |
| S-C4 | `mgmt/routes/settings.py` revoke 门禁 | 先 reconcile 后计数，409 文案 | AC3/4 |
| S-C5 | `runtime/routes/runtime.py` kill_failed 分支 | 回写 kill_failed + kill_attempts+1 | AC6/7 |
| S-C6 | `runtime/routes/runtime.py` 流控 + 列表 | 同判据；列表读前跑 reconcile | AC8 |

## 第 2 批：探测链路

| # | 位置 | 改动 | 验收 |
|---|---|---|---|
| W8 | `cloud_worker.py` 缓存读/写 | worker_version 版本键 | AC13/14 |
| W10 | `cloud_worker.py` 缓存读 | PROBE_CACHE_TTL 单条超期剔除 | AC15 |
| W9 | `cloud_worker.py` 启动序 | 去同步探测 + retry 首轮立即跑 + Lock 串行 | AC10/11/12 |

## 第 3 批：账本 / 租约 / 收割 / 对账（W6 随本批）

| # | 位置 | 改动 | 验收 |
|---|---|---|---|
| W1 | 新增 `agents/sandbox/ledger.py` | 盘上 JSONL 账本（纯标准库） | AC19/20 |
| W2 | `backends/cubesandbox.py::_do_create` | metadata 四键 + timeout TTL+60 | AC21 |
| W3 | `agents/executor.py::_refresh_loop` | 续租 900s/180s + 4h 硬上限 | AC28 |
| W4 | `cloud_worker.py::_sandbox_sweep_loop` | 60s 收割，404=成功，kill 失败不放弃 | AC22/24/26/27 |
| W5 | `cloud_worker.py::_amain` | 启动对账（只报告，按 purpose 分列） | AC23/29 |
| W6 | `_probe_templates_engines` | 探针箱纳账 purpose=probe | AC17/18 |

## 第 4 批：前端

| # | 位置 | 改动 | 验收 |
|---|---|---|---|
| S-C7 | `RuntimesView.vue::revokeCredential` | 消费 409 + confirm 二次确认 | AC31 |
| S-C8 | `shell/locales/{zh,en}/runtimes.json` | 三条文案 | AC31 |

## 提交纪律

- 每批一个原子提交，commit message 全英文；
- 改 bug 必补对应 AC 回归用例；
- 每批附真实 pytest 证据；
- 定向 pytest 用 `env -u PYTHONPATH python3 -m pytest <文件> -q`，禁全量。
---

## 实现与证据（实作记录）

所有证据均来自定向 pytest（`env -u PYTHONPATH python3 -m pytest <文件> -q`），不跑全量。

### 第 1 批：吊销死锁（S-C2…S-C6 + W7）

| AC | 实现 | 用例 |
|---|---|---|
| AC2 | `cloud_worker._cloud_execute_task` egress 分支：kill 前取 `_egress_sid`，shield 上报 `state="killed"`，返回体回带真实 id | `test_ac2_egress_branch_reports_killed_with_sandbox_id`、`test_ac2_egress_report_failure_is_not_fatal` |
| AC3/4/5 | `runtime/public._partition_sandbox_rows` 三态判据（任务终态优先 → last_refresh_at 窗口 → 空/脏值判僵尸）；`_active_window_s()` 可调（默认 1800s） | `test_ac5_three_state_window_boundary`、`test_ac3_stale_task_row_is_not_live`、`test_ac3_missing_task_row_falls_back_to_window`、`test_ac5_empty_or_malformed_last_refresh_is_stale`、`test_active_window_env_override` |
| AC6 | `runtime/routes/runtime.py` 强杀失败回写 `kill_failed` + `kill_attempts=COALESCE(kill_attempts,0)+1`，读命中域优先、跨域回退 | `test_ac6_kill_failed_writes_state_and_attempts`、`test_ac6_kill_endpoint_persists_failed_attempt`、`test_ac6_kill_failed_writeback_falls_back_to_other_domain`、`test_ac6_kill_failed_does_not_block_revoke` |
| AC7 | 强杀成功路径不变（killed，不触发失败回写） | `test_ac7_kill_success_path_unchanged` |
| AC8 | 流控端 `runtime_provider_active_sandboxes` 改调 `runtime public.cloud_sandboxes_active_count`（与门禁同源） | `test_ac8_flow_control_delegates_to_shared_predicate`、`test_ac8_count_failure_does_not_block_build`、`test_ac8_list_runs_reconcile_before_read`、`test_ac8_list_survives_reconcile_failure` |
| AC9 | `reconcile_stale_cloud_sandboxes` 懒清扫：只 UPDATE 置 `stale`+`last_error`，不删行、不调平台、幂等 | `test_ac9_reconcile_marks_stale_without_deleting`、`test_ac9_reconcile_second_run_is_noop`、`test_ac9_reconcile_does_not_touch_platform`、`test_sc4_revoke_gate_reconciles_before_counting` |
| X1 | 判据只在 runtime 域读 `agent_tasks`，无 JOIN / 无回 mgmt | `test_ac5_pure_predicate_has_no_sql_join` |

### 第 2 批：探测链路（W8 / W9 / W10）

| AC | 实现 | 用例 |
|---|---|---|
| AC10/11 | `_amain` 不再 `await` 探测批（`_probe_fail_count = 0`），探测整体交给 `_probe_retry_loop`，**首轮立即执行**（`_first_round` 跳过 sleep/看护等待） | `test_ac11_startup_does_not_block_on_probe`、`test_ac11_retry_loop_first_round_runs_immediately` |
| AC12 | `asyncio.Lock` 串行化 `_report_providers_once`（`_report_providers_once_locked`） | `test_ac12_probe_once_is_serialised_by_lock` |
| AC13/14 | 缓存写带 `worker_version`；读段缺键/版本不一致整文件作废（只作废不删文件，日志含 `old=/new=`）；本机版本为空只 WARN 不作废；版本只读复用 `agent._read_local_worker_version` + `normalize_worker_version`（N1） | `test_ac13_cache_written_with_worker_version`、`test_ac13_missing_version_key_invalidates_cache`、`test_ac14_version_mismatch_invalidates_and_logs_old_new`、`test_ac14_same_version_keeps_cache`、`test_ac14_empty_local_version_does_not_invalidate`、`test_ac14_version_helpers_reuse_agent_single_source` |
| AC15 | `PROBE_CACHE_TTL`（默认 86400）单条 `probed_at` 超期剔除；缓存命中并入的 entries 不覆盖 `probed_at`（否则 TTL 永不到期） | `test_ac15_ttl_prunes_only_expired_entries`、`test_ac15_ttl_env_default`、`test_ac15_missing_cache_file_is_empty_and_silent` |

### 第 3 批：账本 / 租约 / 收割 / 对账（W1–W6）

| AC | 实现 | 用例 |
|---|---|---|
| AC19/20 | `agents/sandbox/ledger.py` 纯标准库 append-only JSONL；last-write-wins；坏行跳过；>1000 行 `.tmp`+`os.replace` 原子压缩；进程内 RLock + per-sandbox 锁；无实例锚 `get_ledger()` 返回 None | `test_ac19_bad_lines_are_skipped_not_fatal`、`test_ac20_append_only_never_rewrites_in_place`、`test_ac20_compaction_uses_atomic_replace_and_keeps_latest`、`test_ac20_concurrent_writers_do_not_corrupt`、`test_ac19_no_instance_anchor_means_no_ledger` |
| AC21 | `_do_create`：metadata 四键（`grape_owner`/`grape_purpose`/`grape_task`/`grape_row`）+ 先落账再建箱 + `timeout=TTL+60`（960/360）；owner 无锚写 `server` | `test_ac21_create_sets_metadata_and_ttl_derived_timeout`、`test_ac21_owner_tag_never_empty`、`test_ac21_probe_purpose_plumbs_through_provider` |
| AC26/28 | `executor._run_cloud_sandbox` 续租 `refresh(duration=900)` 每 180s + 写账本 `lease_expires_at`；`CLOUD_WORKER_SANDBOX_MAX_LIFETIME`（默认 14400s）超时 kill 并以明确错误 fail；续租失败只留痕 | `test_ac26_refresh_loop_renews_lease_and_ledger`、`test_ac26_hard_deadline_defaults_to_4h_and_kills`、`test_ac28_hard_deadline_fails_task_with_explicit_error`、`test_ac28_refresh_failure_does_not_kill_task` |
| AC24/25/29 | `_sandbox_sweep_loop` 60s：候选仅来自账本且 `owner==本实例`；排除活跃任务集；租约过期+宽限或超硬上限才杀；404=成功；kill 失败置 `kill_failed`+`attempts+1` 并下轮重试；平台「资源不足」错误码退避；worker 3 次 kill 失败改为交给收割（不再扔给不存在的 reaper） | `test_ac24_sweep_kills_expired_own_task_box`、`test_ac24_sweep_leaves_live_lease_alone`、`test_ac25_sweep_skips_active_task_boxes`、`test_ac24_sweep_ignores_other_owners_boxes`、`test_ac24_sweep_never_touches_unknown_platform_boxes`、`test_ac29_kill_failure_stays_pending_and_retries`、`test_ac29_resource_busy_backs_off`、`test_ac19_creating_row_without_id_becomes_lost` |
| AC23/25/X5 | `_reconcile_sandboxes_on_startup` 只报告：账本有平台无 → `lost`；平台有账本无 → 按 `grape_purpose` 分列，`server` 显式跳过，**绝不杀** | `test_ac25_startup_reconcile_reports_but_never_kills`、`test_ac25_reconcile_marks_ledger_only_rows_lost` |
| AC30 | 收割间隔 `CLOUD_WORKER_SWEEP_INTERVAL`（默认 60，下限 10） | `test_ac30_sweep_loop_interval_bounds` |
| W6/X2 | 探针批 `purpose="probe"`；平台清点能力经 `backends/api.py::list_sandboxes` + `sandbox_metadata`（`cloud_worker` 无新增裸 SDK import） | 同上 AC21 用例 |

### 第 4 批：前端 409 出路（S-C7 / S-C8）

| AC | 实现 | 用例 |
|---|---|---|
| AC31 | `revokeCredential` → `doRevokeCredential(cid, force)`：409 弹二次确认（标题+后果+服务端 message 转义），确认后带 `?confirm=true` 重发；非 409 仍走 `toast_revoke_failed`；强制成功用 `toast_revoke_forced`。服务端 `confirm=true` 放行并 `FORCED with N active sandbox(es)` 留痕（不 kill 平台箱，v3 裁定） | `test_ac31_revoke_409_offers_forced_path`、`test_ac31_revoke_409_message_is_escaped`、`test_ac31_plain_revoke_still_reported_on_other_errors`、`test_ac31_three_locale_keys_present[zh/en]`、`test_ac31_server_accepts_confirm_and_logs_forced_revoke` |

门禁：`env -u PYTHONPATH python3 -m pytest tests/runtime/test_issue_4453_cloud_worker_hardening.py -q` → 63 passed；
`python3 scripts/check-arch.py` → PASS；`make lint` → exit 0；AGENTS.md §6 三项回归 66 passed；
前端 `npm run build` 通过（`static-dist` 为 gitignore 产物，不入库）。
