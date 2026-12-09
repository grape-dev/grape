# Spec: Issue #5455 — 任务卡片 scene_name 空值按场景注册表回填

## 目标
任务卡片/建单链路在 `scene_name` 为空时按 `scene_id` 从场景注册表回填场景名，并标注来源
（`operator` / `registry` / `none`），使 intake/review/gate/qa 无需二次直读场景注册表。

## 现状
运行时 `issue` 表只持久化 `scene_id`，无 `scene_name` 列；卡片读接口各自用表达式推导名称，
注册表未命中时会回退 `pipelines.json` 的 `default` 名称，且没有来源标注。

## 期望行为
1. 单点解析：`resolve_scene_name(scene_id, repo_key, operator_name) -> (name, source)`。
2. 优先级：开单人显式指定名（`operator`） > 场景注册表（`registry`） > 空（`none`）。
3. 注册表未命中（含 `pipelines.json` fallback）→ `scene_name=""`、`source="none"`，不回退占位文案。
4. 卡片列表 / 卡片详情 / 建单响应三入口使用同一解析函数；建单可传 `scene_name`，落 `carried_context`
   （不新增列、不回刷数据）。
5. 同一 `scene_id` 命中多条注册表记录时，按 `updated_at DESC, id DESC` 确定性选取。

## 验收标准
- [ ] 卡片 `scene_name` 与 `grape scenes detail` 名称一致（source=registry）。
- [ ] 开单人显式名与注册表冲突时保留开单人值（source=operator）。
- [ ] 注册表无记录时 `scene_name` 为空且 source=none。
- [ ] 下游 intake/review 不再需要直读场景注册表。
- [ ] 无数据结构迁移（不加列、不回刷数据）。

## 优先级
P2。