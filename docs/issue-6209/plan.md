# Plan: Issue #6209 任务书仓内基线版本一致性

## 设计原则
- 复用 `skill_materialize.compute_skill_drift`（#1635）与 `skill_mismatch_converge`（#5206），不另起体系。
- 只对 `scope=repo` 的技能启用「任务书仓内基线」比对（仓内技能的真实归属形态）；官方/用户技能保持既有行为，避免误阻断。
- 基线解析失败/不可用 → 不阻断（`baseline_unavailable`），仅在确证两处版本分叉时 fail-closed。
- 所有外部读取可注入（测试离线），生产走 `vcs.api_client.create_client().get_file`。

## W1 技能来源解析扩展（skill_materialize.py）
- `read_skill_version_text(text)`：从文本解析 frontmatter version（`read_skill_version` 复用）。
- `resolve_taskbook_skill_baseline(skill_name, repo_key, branch, agent_type, skill_path, fetch_file)`：
  在任务书引用的目标仓/分支按候选路径（`.grape/skills/<agent_type>/<skill>`、`skills/...`、`.skills/...`、注册 skill_path）读取 SKILL.md，返回 `{available, repo_key, branch, path, version, source="taskbook_repo"}`。
- `build_taskbook_version_check(skill_dir, skill_name, baseline)`：比对物化快照与仓内基线，返回 `{available, fork, package, baseline, package_digest, baseline_digest, kind, source, repo_key, branch, path, reason}`。版本相等时再比对 SKILL.md 内容摘要（归一化后 SHA-256 前 16 位），同版本异内容判 `content_fork`。归一化去除 CRLF、行尾空白与末尾空行/最终换行，仅「实质性行差异」改摘要——同一内容仅尾随空行/最终换行不同不得判分叉（AC2 版本一致零副作用）。
- `evaluate_taskbook_version(...)`：direct/worker 共用入口，收敛「解析 + 比对」重复序列。

## W2 一致性校验与 fail-closed（skill_materialize.py / skill_mismatch_converge.py）
- `verify_skill_execution_consistency(..., taskbook_check)`：分叉时 `ok=False, source="taskbook_version_fork"`，reason 点名两处版本与来源；门禁经既有 `skill_mismatch_error` → `[skill_mismatch]`。
- `materialize_skill_with_fallback` 不接 `taskbook_baseline`：物化本身不耦合版本比对，比对在调用点经 `evaluate_taskbook_version` 完成，结论写入 `evt["_skill_materialize"]["taskbook"]` / `task["_skill_materialize_meta"]["taskbook"]`。
- `skill_mismatch_converge` 复用既有 `[skill_mismatch]` 收敛出口，无需新增判定逻辑。

## W3 派发单与日志留痕（dispatch_decision.py）
- `dispatch_decision.build_skill_version_fork_detail` / `format_skill_version_fork_detail`：结构化比对明细（两处版本、来源、仓/分支/路径），供日志/事件来源行透传。
- 版本分叉经既有 `verify_skill_execution_consistency` 门禁 fail-closed：`ok=False, source=taskbook_version_fork`，reason 点名两处版本与来源，进入 `[skill_mismatch]` 失败收敛与派发失败明细；**不伪造 dead-letter 台账路径**（该路径在调度侧无可达生产调用点，Issue #6209 复审删除）。
- direct/worker 物化后将 `taskbook` / `version_ok` 写入 `evt["_skill_materialize"]` / `task["_skill_materialize_meta"]`；分叉写 `evt["_skill_version_fork"]` 并由 direct_executor 落 `agent_logs`，对齐/不可用同样落结构化字段与日志（W3 不再只覆盖分叉路径）。对齐/不可用留痕带两处版本与来源（`format_skill_version_fork_detail`），保证 AC3 追溯完整。
- 启用前提不依赖 worker 侧 DB：服务端 claim 时 `_attach_skill_scope_meta` 将 `skill_scope`/`skill_owner`/`skill_path` 随任务载荷下发；worker `get_skill_by_id` 失败（空库/异常）时以载荷兜底解析 scope，避免因 DB 不可用静默跳过 `taskbook_check`（fail-open）。

## W4 测试
- 扩展 `tests/runtime/test_issue1635_skill_baseline_drift.py`（回归不破坏）。
- 新增 `tests/runtime/test_issue6209_taskbook_baseline.py`：基线解析、一致/不一致、内容摘要分叉、门禁阻断、direct/worker 集成、比对明细结构化字段。

## 风险与处置
| 风险 | 处置 |
|------|------|
| 目标仓/分支解析歧义 | 解析失败 → baseline_unavailable，不阻断；派发单记录实际来源 |
| 跨仓回退宿主分支误判 | 仅目标仓 == 宿主仓时才回退宿主工作分支；跨仓缺分支则按目标仓默认分支解析（不回退宿主分支） |
| 误伤官方/用户技能 | 仅 scope=repo 启用；其它 scope 行为不变 |
| 外部 VCS 读取慢/失败 | 失败 fail-open（不阻断）且只记日志；测试可注入 fetch |
| 兼容旧调用 | 新参数全部可选，默认 None 保持既有行为 |