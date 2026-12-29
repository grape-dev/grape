# Plan: Issue #6843

## 根因

issue 列表页的场景筛选取值域来自「当前已加载的 issue 行」的 `scene_id/scene_name`。
仓库列表默认服务端分页，未出现在当前页的 issue 所带场景不会进入下拉，已应用场景因此缺失。

## 方案

场景选项改由服务端按仓库关联场景全量去重返回，与 issue 行分页解耦。

1. `src/domains/mgmt/pipeline_config.py`：新增 `get_scene_options_for_repos(repo_keys, q)`，
   复用 `get_scenes_for_repos` 的批量查询，按 `scene_id` 去重（同一场景在多个仓库别名键下
   的副本只留第一份），支持 `q` 过滤，按展示名排序，输出 `{id, name, scene_name}`。
2. `src/domains/mgmt/public/__init__.py`：跨域契约口 `scene_options_for_repos`。
3. `src/domains/runtime/routes/issues.py`：
   - `GET /api/issues/{owner}/{repo}/scene-options`（`q` 可选）返回全量去重选项；
   - `GET /api/issues/{owner}/{repo}` 响应附带 `scene_options`（与列表分页/筛选无关）。
   - 仓库键候选集复用 `_repo_keys_of`（跨 provider + 实际大小写），与 issue 列表同源。
4. `IssuesView.vue`：筛选弹层新增「场景」单选区，选项取自列表响应的 `scene_options`；
   选中后仓库全部视图下发 `scene_id=` 服务端过滤并本地兜底过滤；选项数超过阈值时显示搜索框。
5. 文案键补 `locales/{zh,en}/tasks.json`，Vue 不新增中文字面量。

## 测试

- `tests/runtime/test_issue_6843_scene_options.py`：
  多场景（>20）全量返回、跨别名键同 `scene_id` 去重、`q` 搜索、非法/缺失参数、
  issue 列表带 `scene_options` 且 `scene_id=` 过滤只返回该场景 issue。
- `tests/js/test_issue_6843_scene_filter.js`：下拉取全量选项、阈值触发搜索、
  选中下发 `scene_id` 并本地过滤。