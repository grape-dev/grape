# Plan: Issue #7926

## 方案
1. 新增 `repo_dispatch_policy`：按 VCS 仓库元数据（`get_repo_info` 的 `private`/`visibility`）解析真实仓库可见性，未知/异常/无 token 一律 fail-closed 判私有，带进程内 TTL 缓存；定义公共 worker 拦截与专属 workagent 授权判据（repo 档归属匹配、user 档 owner 匹配、global/local 排除）。
2. 派发入口统一调用策略：
   - `get_scene_pool_engine_ids`：私有仓未绑定/绑定仅公共 worker/场景查询失败均 fail-closed，不再回退广播。
   - `pick_engine`：私有仓未绑定不回落会话主引擎，绑定候选过滤专属 workagent。
   - `selector_candidate_engines` / `selector_enqueue_failure_reason`：私有仓过滤公共 worker，零命中给出明确原因码。
   - `resolve_directive_engine`：私有仓拒绝定向到公共 worker。
   - `scene_binding_stage` / `scene_dispatch_failure_reason`：私有仓失败阶段与原因码可追溯。
3. 重派与入队路径：私有仓无专属池时不向公共 worker 贴证/兜底（`redispatch_flow` / `routes/events` / `event_pipeline`）。
4. 认领层兜底：`claim` / `claim_by_tag` 对私有仓任务拒绝公共/未授权 worker，公共 worker 永不接收私有仓任务。
