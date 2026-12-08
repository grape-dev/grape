# Task Breakdown: Issue #5455

- [x] 单点解析函数 `resolve_scene_name`（operator > registry > none）。
- [x] 注册表多记录确定性排序。
- [x] 卡片列表 `_query_tasks` 接入并输出 `scene_name_source`。
- [x] 卡片详情 `_get_issue_pipeline` 接入并输出 `scene_name_source`。
- [x] 建单链路支持 `scene_name`，落 `carried_context`，响应回填名称与来源。
- [x] 回归测试覆盖空值回填 / 冲突 / 缺失三路径。
- [x] `make lint` / `scripts/check-arch.py` 通过。