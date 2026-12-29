# Issue #7725 — 实现方案

1. `pipeline_config.py`：新增 `resolve_repo_default_scene`（按 repo_key 校验启用场景副本，失效确定性回退空串并返回 source）；`minimal=True` 时仍从 nodes_json 轻量计算 `node_count`；`get_pipeline_config` 补充 `node_count`。
2. `user/db.py`：`get_repo_scene` 委托统一 resolver；新增原始读写 `get_repo_scene_raw`、`set_repo_scene_verified`（校验仓内副本、写后回读、失效场景缓存）；`set_repo_scene` 写后失效缓存。
3. `repos.py` / `templates.py` / `org_provision.py`：默认场景写入点校验目标属本仓副本，写后回读并失效缓存；市场应用、场景应用与副本创建不改写已配置默认场景。
4. `org_dispatch_scene.py`、`dashboard.py`、`issues_center.py`、`event_pipeline.py`：默认场景解析统一走 resolver，返回/透出 source。
5. `scenes.py`：`list_scenes` / `list_scenes_with_pipeline` 输出与节点同源的 `node_count`。
