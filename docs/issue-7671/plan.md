# Plan: Issue #7671

## 方案

写入侧（`src/domains/runtime/project_info/builder.py`）产出结构化引擎错误原因并净化
`engine_version` 与降级详情；读取侧在既有 `normalize_project_info_response` 基础上抽出
`normalize_project_info_meta`，两个读取入口共用，为旧基线派生原因并清理异常文本。
错误码与提示文案只在 builder 域定义一处。

## 实现路径

1. `builder.py`
   - 新增 `ENGINE_ERROR_*` 常量与 `ENGINE_ERROR_HINTS` 文案表。
   - `_engine_error_from_probe()` 区分 `engine_missing` / `engine_probe_failed`；
     `_clean_engine_detail()` 将原始异常文本归一为可读提示。
   - `build_project_info` 每次构建刷新 `engine_version`（真实版本或空串），
     按分支写入 `engine_error_code` / `engine_error_hint`；未索引分支在引擎版本
     可用时写 `engine_index_missing`，文档型与正常基线条目清空引擎错误。
   - `_CODEGRAPH_UNINDEXED_MARKERS` 补充新版 CLI 无索引文案。
   - `normalize_project_info_meta()` 读取侧统一归一：净化异常文本版本、为
     `codegraph_unavailable` / `codegraph_index_missing` 旧基线派生
     `engine_missing` / `engine_index_missing` / `engine_probe_failed`。
   - 恢复 `dev-liufei` 合并丢失的 `doc_index` / `docs_only` / `unindexed` 接线，
     否则 `build_project_info` 在 `docs_only` 分支抛出 `NameError`。
2. `engine/service.py`
   - `load_project_info` 与 `load_project_info_with_obs` 的 OBS/本地两条读取路径
     返回前调用 `normalize_project_info_meta`，并同步写回 `.metadata.json` 内容。
3. `runtime/public/__init__.py` 的 `load_project_info` 委托 service，天然获得同一归一。

## 测试

- `tests/runtime/test_project_info_builder.py`：引擎四分支、新版无索引文案、
  旧基线归一 helper 单测。
- `tests/kernel/test_project_info.py`：`load_project_info`、
  `load_project_info_with_obs`、`public.load_project_info` 三入口归一一致。