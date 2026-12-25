# Issue #7463 — 遗留项处置矩阵

目标基线：`dev-zj`（派发快照 `749ec0e49d`）；canonical 落点 `src/domains/runtime/engine/**`。
完整 Spec：Issue 评论 211499636（Spec v2）。QA 出处轮次按原双轨报告轮次登记。

| # | 项 | 处置 | 落点/证据 | QA 出处 |
|---|----|------|-----------|---------|
| 1 | CS2-09 direct_executor 拒执行分支深嵌套 | 已修 | `direct_executor.py` 提取 `_refuse_skill_consistency`，判定体早返回 | 第 13 轮 |
| 2 | OBS 键按 `task["skill"]` 取键 | 已修 | `agent.py` `_select_obs_ref_key` 复用 `local_claimer._obs_key_from_skill_files`；物化、接管资产（`takeover._obs_key_assets`）、重拉（`_repull_bound_skill`）与 requeue 预检（`scheduler._requeue_workspace_preflight`）均调用该单一判据 | 第 13 轮 / 第 2 轮 REQ-D14 |
| 3 | `utcnow()` DeprecationWarning | 已修 | `agent.py` 重拉轨迹（`_repull_bound_skill` 1 处）与 `direct_executor.py`（8 处）共 9 处改 `datetime.now(timezone.utc)` | 第 13 轮 |
| 4 | CS2-04 成功/限速跳过不置 `cause`，另用 `throttled` | 已修 | `skill_materialize.repull_registered_skill` 成功已清 `cause`；限速跳过新增 `throttled=True`（保留 `cause`/`rate_limited` 兼容既有消费侧），`agent.py` 轨迹同步携带 | 第 16 轮 |
| 5 | F4 `_ENGINE_SCOPE_MISMATCH_ALERT_TTL` 默认 0 | 已裁定（不适用本树） | 常量与 `docs/issue-6828/pending-values.md` 只在 `feat/issue-6828`（PR #3826），`dev-zj` 无该机制；TTL=0 语义为「关闭去重、每次都告警」，非故障性空转。建议维护者按实测在 3600s 与删除机制间二选一，本单不引入未测量默认值 | 第 16 轮 |
| 6 | CS1-17 `alert_state` 别名 | 已裁定（不适用本树） | `dev-zj` 的 `src/kernel/log_dedupe.py` 无 `alert_state`/`alert_once`（仅 `WindowDeduper`），别名不存在 | 第 17 轮 |
| 7 | queue_starve user 档比较收敛 `norm_uid` | 已修 | `queue_starve._scope_covers` 两侧统一 `norm_uid` + `has_user_id` | 首轮分诊 |
| 8 | F6 lint.yml 后端 pytest step 归位 | 已裁定（不适用本树） | 被指认的 #6828 pytest step 随 PR #3826 才新增，`dev-zj` 的 `lint.yml` 无比 step；既有 step 批量位于 `frontend-browser-baseline`，随 #3826 合入时按语义 job 一并归位 | 第 16 轮 |
| 9 | F7 PR #3826 描述 diff/用例计数陈旧 | 已修 | PR #3826 body 同步为 6 文件 `+339/−33`，套件 10 passed、`#6719` 19 passed | 第 16 轮 |
| 10 | CS2-05 注释「同一枚 env」 | 已裁定（不适用本树） | 该注释与 `env_int` 收敛只在 PR #3826 的 `event_pipeline.py`；`dev-zj` 无对应文本 | 第 16 轮 |
| 11 | retry_trail / 限速窗口 fail-red 用例 | 已并入跟踪单 | 并入 `grape-test#1185`，本单不实现用例本体 | 第 16 轮 |
