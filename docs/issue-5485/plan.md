# Issue #5485 — 方案设计

## 判定口径
`validate_org_scene_entry` 中 `is_org_scene` 由显式类型来源决定：

1. 当前仓库场景行 `scene_type == 'org'`（大小写、首尾空白不敏感）；
2. `scene_is_org_scoped(scene_id)` 模板来源探测：其它仓库 `scene_type='org'` 行、
   `scene_market` `source='official' && scope='org'`、`pipelines.json` 文件模板
   `scene_type='org'`。

场景行上的 `org_id` 只是 `backfill_org_id_by_repo` 写入的归属标记，不参与类型判定；
唯一保留的 `org_id` 兜底是「该组织配置的入口场景」（`org.scene_id == scene_id`），
用于兼容 `scene_type` 尚未迁移成 `'org'` 的存量入口场景。`scene_org_id` 仍用于组织
场景的「仓库/场景同属一个组织」校验。

`2026-12-05` 修订：组织仓库允许使用普通场景（组织级同样支持「通用开发」），
仅拒绝「组织场景 + 非组织仓库」。

## 报错话术
`is_org_scene and not is_org_repo` 的 400 返回：
`仓库/场景类型不匹配：is_org_repo=<0|1>，scene_type=<实际值|未设置>，is_org_scene=<0|1>（模板来源）。`
随后按失败侧给出可执行指引（当前场景是组织场景但仓库不是组织仓库 → 改用组织仓库）。
仅输出布尔/类型值与来源标签，不暴露内部组织 id。

## 回填约束
`backfill_org_id_by_repo()` 只 `UPDATE ... SET org_id`，不触碰 `scene_type`；用回归
测试验证「回填写入团队 org_id 后，普通场景仍是 standard，建单仍返回 `is_org=False`」。

## 存量数据
普通场景不再因 `org_id` 归属被误判为组织场景后，受影响的 6 仓库 / 8 场景普通场景
自动恢复建单，无需改写场景类型或清空归属。存量 532 个带 `org_id` 的普通场景同样
不再被误判，无需全量清洗。

## 测试
- 四组合：普通/组织仓库 × 普通/组织场景。
- 团队 org_id 归属的普通场景（含回填前/后、重复回填）建单结果一致。
- 个人组织场景、`'0'`/`'0.0'` 哨兵、模板来源判定的既有用例保持通过。
