# Plan: Issue #5938

## 1. 统一绑定读侧（pipeline_config）
- `get_scene_engine_binding` 作为唯一真源，内部：
  - `repo_key` 先按原值、再按 `from_repo_key` 归一值查询场景配置（消除带/不带平台前缀的分叉）。
  - 场景配置未解析到节点时，按 `user_id` 兜底查个人场景（`scene_market scope=user`）。
  - 保持四态 `no_scene/no_node/unbound/bound` 与 uids 优先、ids 回落。

## 2. 派发池解析（engine_select）
- `pick_engine`：读 `get_scene_engine_binding`；uids 非空走 `_engines_by_uids`，否则 ids 走
  `_engines_by_ids`；候选顺序/过滤/选择逻辑不变。
- `explain_engine_selection`：同源读 binding；uid 绑定解析为 runtime_id 填入
  `bound_engine_ids`，新增 `bound_engine_uids`、`binding_status` 便于互证；candidates/pool/selected
  复用同一成员快照。
- 新增阶段诊断 `scene_binding_stage`（结构化）+ `scene_binding_is_bound`（布尔），失败文案
  `scene_dispatch_failure_reason` 按阶段输出，保留既有可读关键词。

## 3. 派发失败文案（event_pipeline）
- `pick_engine` 返回 None 时：若场景为 bound → 用 `scene_dispatch_failure_reason` 的分阶段原因；
  否则保留 `_engine_unavailable_reason_5294`（含开关提示）。
- `pool_engine_ids is None` 时：优先分阶段原因，`scene_missing` 仍优先原因码。

## 4. engine-status 口径
- uid 节点优先按 uid 解析 runtime_id（与 binding 一致），无 uids 才用 ids。
- `org_id`：显式绑定派发不参与过滤（按引擎身份）；`/engine-status` 与 explain 同尺。

## 5. org_id 写侧阻止
- `_validate_scene_engine_ids` 增加 `org_id` 入参；非个人组织场景绑定
  `org_id` 非空且不匹配的引擎 → 400 明确提示；global 引擎（org_id 空）平台共享放行。
- 调用点传入 `user.get("org_id")`。

## 6. 回归测试
- uid 绑定：explain bound/pool/selected 非空且解析出 runtime id；pick_engine 命中。
- 阶段文案：deregistered / tag_filtered / heartbeat+all_offline 分类。
- repo_key 带前缀与不带前缀结果一致；org 写侧跨组织拒绝、global 放行。
- engine-status 与 explain 对同一 uid 场景互证。