# Issue #4996 — 实现方案

1. `src/kernel/scene_policy.py`
   - `GIT_CREDENTIAL` 开启 `allow_authorized_repos`，新增
     `CROSS_REPO_NOT_LINKED`。
   - `decide()` 统一按目标平台归一授权仓，继续执行同平台校验；决策结果携带
     `linked_repo`、`authorized_scope`、`missing`。

2. `src/domains/mgmt/routes/repos.py`
   - 从会话任务反查场景 `linked_repos` 与 Issue carried_context 实现仓。
   - 换券 403 返回四项诊断字段；授权仓库没有可用凭据时返回 424
     `CREDENTIAL_NOT_CONFIGURED`。

3. `src/domains/runtime/pipeline/event_pipeline.py`
   - `_task_linked_repos()` 合并场景关联仓与 Issue/A2A 实现仓；实现仓带
     `target=true`，并按 repo_key 去重。
   - 正常入队与重派共用该装配逻辑。

4. `src/domains/runtime/engine/repogit.py`
   - `target_linked_repos_from_env()` 仅解析显式目标项。
   - `target_repo_writable_block()` 对目标仓取 token、建 worktree、探测 git
     元数据可写；缺失/失败返回 `_started=false` 阻断结果。
   - 新增 `target_repo_writable` 建树失败阶段。

5. `src/domains/runtime/engine/agent.py` / `direct_executor.py`
   - 主仓 worktree 建立后、技能物化前执行目标仓探测，worker/direct 语义一致。
   - 失败分别返回 `_error` 或 `fail_task + failed event`；异常解析归为
     `target_repo_unresolved`。
   - 复用预建目标 worktree，普通关联仓初始化时按目录去重，避免重复建树。
