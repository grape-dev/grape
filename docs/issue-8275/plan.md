# Issue #8275 — 实施计划

1. `src/kernel/config.py`
   - 解析 `GRAPE_LOG_QUIET` 与 `GRAPE_LOG_STDERR_LEVEL`；
   - stderr StreamHandler 使用独立级别，安静模式默认 ERROR，显式级别覆盖；
   - 安静模式下抑制 `_warn_stderr` 降级提示，保留文件日志级别。
2. `src/domains/runtime/engine/branch_guard.py`
   - 抽出入安静日志环境的共享代码片段；
   - `_hook_entry_code` 与 `_hook_runtime_entry_code` 均在加载守卫模块前应用；
   - 模板内容变更同步递增 `HOOK_TEMPLATE_VERSION` 至 `2028-19`，使存量 hook 被重写升级。
3. `tests/runtime/test_issue_8275_branch_guard_log_noise.py`
   - 覆盖配置安静抑制、显式 stderr 级别覆盖；
   - 覆盖真实导入链在安静前后 stderr 差异；
   - 覆盖本地入口模板与运行时入口模板的静默与 fail-open 告警可见性；
   - 覆盖存量 `2028-18` hook 重写升级后携带安静日志开关。
4. `.github/workflows/lint.yml`
   - 登记本单新增回归套件，确保 CI 实际执行。
5. `docs/issue-8275/`
   - 记录需求、方案与任务拆解。
