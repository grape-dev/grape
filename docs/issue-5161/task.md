# Task: Issue #5161

- [x] 定位回炉/claim/派发缺口语义与 AGENTS.md 写入方
- [x] 在 `_requeue_no_progress` 回炉成功后增加工作区/技能预检
- [x] 就绪即跳过，工作区缺失时复用既有建树入口
- [x] 技能缺失时复用 direct 物化入口
- [x] 失败显式告警 + 结构化诊断
- [x] 目录存在性断言（cwd / worktree gitdir / AGENTS.md / .skills）
- [x] 回归用例（重建/跳过/失败/延期/回炉触发）
- [x] QA 复审修复：技能就绪只认绑定名/声明 fallback（异名/stale 不误判）
- [x] QA 复审修复：预检先于置 pending（锁内只读快照 → 锁外预检 → 回炉事务）
- [x] QA 复审修复：活工位缺 AGENTS.md 从共享基线补回
- [x] QA 复审修复：消费 `evt["_skill_materialize"]`（degraded 显式告警）
- [x] QA 复审新增回归：异名/stale、声明 fallback、degraded、AGENTS.md、claim 交错
- [x] QA R2 修复：bare 基线按 `HEAD:AGENTS.md` 对象库判定/补回（不再以 `base/AGENTS.md` 文件为前置）
- [x] QA R2 修复：确认部署未共享卷，远端（`queue_remote`）预检 deferred，AGENTS.md 在 worker/direct claim 侧同源修复
- [x] QA R2 修复：fallback 声明写入 `.skills/.grape_skill_fallback.json`，下次预检不再重复物化
- [x] QA R2 修复：非 git agent 的 `.skills` 由执行侧 `_materialize_worker_skill` / direct 物化覆盖（预检不重复承担）
- [x] QA R2 修复：文档「预检先于回炉提交」口径与实现对齐；提交补 `Signed-off-by`
- [x] `tests/runtime/test_repogit.py`、`test_issue_3482_workspace_order.py`、
      `test_issue_2245_git_writable.py`、`test_issue_2793_no_progress.py` 回归通过
- [x] `scripts/check-arch.py` 通过；F821/F811/db_lock 门禁通过
      （`make lint` 的 duplicate-defs 命中为基线既有 `sandbox/ledger.py`，非本单改动）