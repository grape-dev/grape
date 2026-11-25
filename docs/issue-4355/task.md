# Issue #4355 任务拆解与验收对照

## 任务

| # | 任务 | 产出 |
|---|---|---|
| T1 | 分查询计时基线（真实运行库 + 真实代码） | 归因表（`plan.md` §1） |
| T2 | 分页 / completed 探针 SQL 对齐联合索引（MySQL 注入 `FORCE INDEX`） | `src/domains/runtime/public/__init__.py` |
| T3 | 轮级 + 断链内部分段计时插桩 | `src/api/patrol.py`（`phases=[...]` 日志） |
| T4 | 轮内批量证据 `_ScanEvidence` + 5 个批量读口 | `src/api/patrol.py`、`src/domains/runtime/public/__init__.py` |
| T5 | 回归测试（分页形态/探针计时/零候选常量/批量等价/异常清理） | `tests/mgmt/test_issue_4355_patrol_keyset_cursor.py`、`tests/mgmt/test_issue_4355_patrol_scan_batch.py` |
| T6 | 真库等价性校验（限流抽样 600 候选，逐字段比对） | 差异 0（`plan.md` §5） |
| T7 | 回归用例接入 CI 门禁（PR #2232 复审 Required） | `.github/workflows/lint.yml` 新增 `issue #4355` step |

## 验收对照

| AC | 判据 | 证据 |
|---|---|---|
| ① 1 小时 `slow scan` WARN 归零 | 单轮 < 30s（3.8s / 7.1s 两档实测） | 需灰度部署后 4 台主控日志确认（重启需批准，未在本 PR 内执行） |
| ② 分查询计时对比 | 归因表 + 轮内 phases/分段计时 | `plan.md` §1/§4，`test_detect_reports_phase_timings`、`test_short_circuit_scan_logs_probe_phase_timings` |
| ③ `EXPLAIN` 命中联合索引 | `key=idx_tasks_status_completed_id`（SQLite 用例）；MySQL 侧实测仍有 filesort，代价已记录 | `test_explain_hits_composite_index_without_full_scan`、`plan.md` §2 |
| ④ `candidates=0` 常量级探针 | 恒 5 条 `LIMIT 1`，零批量预取 | `test_zero_candidate_round_keeps_five_probes_and_no_batch_prefetch` |
| ⑤ 现有测试通过 + 新增回归 | 新增 11 + 12 条；三个文件经 `.github/workflows/lint.yml` 的 `issue #4355` step 常跑（36 例，CI 可复算） | 两个 `test_issue_4355_*` 文件 + `test_issue_3813_patrol_scan_cost.py` |

## 未在本 PR 内完成（需人工/后续环节）

- M3 灰度 4 台主控并观察 1 小时告警归零：部署与重启需 owner 批准；
- 分页形态取舍（AC③ 与本查询单页成本的冲突）需 reviewer 拍板（`plan.md` §2）；
- 判定循环剩余热点 `derive_next_target_from_scene`（场景/流水线解析 ~1.8s/4k 候选）可
  后续按同款「轮内一次解析 + 轮内记忆」处理。
