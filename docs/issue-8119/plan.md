# Plan: Issue #8119

## 设计要点

- 根因：worker 运行包 `MANIFEST` 只打包 `src/api` 中部分模块，缺少 `src/api/event_rule.py`；`event_pipeline` 顶层导入 `src.api.event_rule`，导致 `executor._apply_runtime_env_contract` 延迟导入 `fill_issue_id_env` 时抛出 `ModuleNotFoundError`，被 WARNING 捕获后仅输出原始异常，且日志行无 `task_id`。
- 修复根因：在 `MANIFEST` 增补 `src/api/event_rule.py`，并在 `WORKER_REQUIRED_IMPORTS` 登记 `src.api.event_rule` 与 `src.domains.runtime.pipeline.event_pipeline`，使构建前覆盖守卫拦截漏打包。
- 解析器容错可诊断：`_resolve_import_failure_detail` 对 `ImportError` 输出 `missing_module=` 与 `available_api_modules=`（`pkgutil.iter_modules(src.api.__path__)`），非导入异常输出类型与原因。
- 日志检索：resolve failed 日志行加入 `[task <task_id>]`（与 `logs.extract_context` 正则匹配）、`seq=`、`backend=`；`emit_issue_id_env` 同步携带 `[task <task_id>]`。

## 改动文件

- `src/kernel/worker_package.py`
- `src/domains/runtime/agents/executor.py`
- `src/domains/runtime/pipeline/event_pipeline.py`
- `tests/runtime/test_issue_8119_env_contract_resolve_failure.py`
- `docs/issue-8119/spec.md`
- `docs/issue-8119/plan.md`
- `docs/issue-8119/task.md`

## 验证

- `python -m pytest -q tests/runtime/test_issue_8119_env_contract_resolve_failure.py tests/runtime/test_issue_6534_issue_id_injection.py tests/runtime/test_issue_5030_event_type_backfill.py tests/runtime/test_issue_4887_assembly_selfcheck.py`
- `python scripts/check_duplicate_defs.py`
