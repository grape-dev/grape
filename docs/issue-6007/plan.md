# Plan: Issue #6007 实现方案

## 根因
`_scene_binding_valid` / `_scene_binding_active` 只在「存在场景行但全部 is_active=0」时判失效；
行不存在一律按有效处理。场景重建为硬删除 + 新 id 后，旧绑定 id 在注册表任何来源都不存在，
仍被注入 `GRAPE_SCENE_ID`，Agent 执行 `scenes detail` 必然 404。

## 改动
1. `src/domains/mgmt/pipeline_config.py` 新增注册表单一口径：
   - `scene_registration_status`：active / inactive / missing / unknown（查询异常 unknown 保守按有效）；
     来源覆盖 repo/全局场景行 → `scene_market` 官方模板 → `pipelines.json` 精确命中。
   - `resolve_scene_replacement`：旧 id 名称可还原时找同名启用场景（重建后新 id）。
   - `resolve_unique_scene_candidate`：旧 id 硬删除、名称不可还原时，仅当仓库恰好一个启用场景才接续。
   - `scene_candidates`：scenes detail 失败时的同名 / 同 scope 候选列表（不盲猜）。
2. `src/api/session_store.py` / `event_pipeline._scene_binding_valid` 改用注册表状态：
   失效 → 同名替代 → 唯一同 scope 候选 → 仓库默认场景 `dev_scene` → 未绑定（空串）。
3. `event_pipeline._issue_authoritative_scene` 在绑定失效时返回同名/唯一替代，保持执行前校正一致。
4. `src/domains/mgmt/routes/scenes.py` 的 404/409/403 错误详情追加 `candidates[]`（保留原状态码/错误码）。
5. help 文档与仓内 runbook（org-intake / qa）补充 `scenes detail` 404 → `scenes list` 反查降级。

## 兼容性
- `pipelines.json` 内置场景、`scene_market` 官方模板绑定的 manifest 仍判有效，保留 #568/#1745 契约。
- 注册表查询异常按有效处理，不因 DB 抖动误清空任务快照。
- 仓库当前没有任何启用场景时不判 missing（无法区分旧 id 与尚未落库的绑定），沿用保守口径。
- 原有错误状态码（404/409/403）与 `error_code` 不变，仅新增候选字段。

## 不改动
- 场景节点编排/派发算法、历史失效绑定的一次性迁移。
- `coding-cli` 等技能资产不在本仓库（属 grape-skills），本文档提供降级口径供其引用。