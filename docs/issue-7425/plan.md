# Plan: Issue #7425

## 产出侧（`src/domains/runtime/project_info/builder.py`）
- `_codegraph_engine_version()` 失败返回空串，异常文本不再写入 `engine_version`；
- 新增 `_section_available()` / `_sections_available()`：按章节文本是否占位（`N/A` 开头）给出 `meta.sections_available`；
- 新增 `build_files_index(files, meta)`：`files` 字典的列表投影，`available` 按内容非空判定，`reason_code` 在降级基线/空内容时说明原因；
- 各降级终态写入 `meta.degraded_reason{code,detail,stage}` 与 `meta.fallback[{source,command}]`；成功态写空对象与空数组。

## 传输侧（`src/domains/runtime/public/__init__.py` -> `src/domains/mgmt/routes/repos.py`）
- public 暴露 `build_project_info_files_index`，repos 路由组装 `files_index` 并加入响应；
- 路由响应声明 `response_model`，使 OpenAPI schema 显式表达 `files`/`files_index` 形态；
- 路由 `description` 补写明两种形态与降级取数指引（CLI `--help` 由此同步）。

## 契约与文档
- `contracts/openapi_baseline.json` `change_reason` 记录本次新增字段（仅新增、不改既有语义）；
- 接口文档补充出参形态与降级语义说明。

## 测试
- 降级/正常双态：`files_index` 结构、`degraded_reason`、`fallback`、`engine_version` 无异常文本；
- 兼容回归：`files` 仍为字典、`meta.note` 存在。