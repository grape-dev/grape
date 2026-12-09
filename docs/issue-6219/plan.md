# Plan: Issue #6219

## 交付边界
本仓 `grape-dev/grape` 是共享组件仓，不含 vod 运行时（Java `hdvodmngservice`）。按
Issue #5217 的跨仓交付模式：本仓交付「唯一实现 + 接入契约 + 回归测试」，vod 侧改动清单
落在 `integration.md`。

## 实现拆解
1. `run_result_ingest`（新模块，仅依赖标准库 + 同域 `run_stage_meta`）
   - `read_stage_status` / `chain_all_success`：按 `<run>/<stage>/meta.json` 判段成；
   - `scan_ingest_candidates`：五段全成且 `result_exists(run_id)` 为假 → 候选；
   - `ingest_run_once`：判重 → 抢 run 锁 → 二次判重 → `ingest`，失败不抛；
   - `sweep_ingest`：看门狗兜底入口，返回本轮统计；
   - `is_safe_run_id`：拼路径前拒绝路径分隔符/`..`/隐藏目录。
2. `service_token`（扩展，向后兼容）
   - `generate_service_token(..., scope="")`：有 scope 时输出 5 段令牌；
   - `verify_service_token(..., expected_scope="")`：4/5 段均解析，`expected_scope`
     要求 5 段且匹配；
   - `PERSIST_SCOPE` + `generate_persist_service_token` / `verify_persist_service_token`。
3. 文档：`spec.md` / `plan.md` / `task.md` / `integration.md`。
4. 回归：`tests/runtime/test_issue_6219_run_result_ingest.py`、
   `tests/kernel/test_issue_6219_service_token_scope.py`。

## 兼容与安全
- 旧 4 段令牌格式、`expected_target` 语义不变；
- 单机模式（无 `GRAPE_SERVICE_SECRET`）保持既有跳过语义；
- `expected_scope` 非空时旧无 scope 令牌被拒（最小权限）。