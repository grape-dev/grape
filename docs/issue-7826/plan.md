# Issue #7826 方案设计

1. `dispatch_decision.py` 新增 `select_dispatchable_candidate`，复用 `evaluate_engine_dispatch` 的 `dispatch_blocked` 判定并按候选顺序返回首个可派引擎；无可用候选时返回 `reason_code`/`reason_codes`/`blocked`/`candidates`。`evaluate_dispatch_candidates` 支持注入 `provider_capacity_reader`。
2. `redispatch_flow.py` 的 5 处裸 SQL 选机统一收敛到 `_redispatch_select_engine_row`：先按 tag+scope+online/healthy 查候选（保持 `busy_slots ASC` 排序），再经统一派发判定过滤 `dispatch_blocked`，保留远端优先/本机回退语义。
3. 选机结果写入回执 `engine_selection`（状态、原因码、被屏蔽候选明细），无可用候选时记录 warning 并置 `runtime_id=0` 由认领链承接。
4. 新增 `tests/runtime/test_issue_7826_redispatch_dispatch_blocked.py` 覆盖 low_score、executor_unverified 与全候选被屏蔽三类场景。