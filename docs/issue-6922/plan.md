# Plan: Issue #6922

## 调用链

1. mgmt 启动 `grape_server` → `authz_global.install(app)`。
2. `install` 用 `build_registry(app)` 扫描路由，按路径推导能力码与作用域。
3. 请求进入全局中间件：命中模块 → `effective_mode(capability)` → shadow 记录 / enforce 拦截。
4. BFF 配置面仍走 `authz_pep_guard` 显式守卫，`authz_pep.mode_for` 复用同一模块级 enforce 列表。

## 实施步骤

1. `authz_pep` 抽出 `module_enforced`，`mode_for` 与全局层共用模块匹配。
2. `authz_global.build_registry` 展开 FastAPI 延迟 include 的 `_IncludedRouter`，让清单覆盖真实路由。
3. 新增白名单加载（缺失/坏 JSON/坏条目降级 + warning）、`effective_mode`、`manifest_level`、
   `module_inventory` 与启动摘要。
4. 全局中间件按条目档位判定；enforce 拒绝 403 PERMISSION_DENIED，shadow 仍 200 但落 decision_log。
5. 新增统一清单脚本：能力门禁 + 路由/守卫两列清单 + 白名单齐备性，FAIL 退出码 1。
6. 补测试：路由展开、启动摘要理由/复核日期、白名单降级、enforce 403、shadow decision_log、脚本 PASS。
7. 判定流水留存回收：`prune_decisions` + mgmt 小时级循环，窗口由
   `GRAPE_AUTHZ_DECISION_RETENTION_DAYS` 给定。

## 回滚

单模块：移出 `GRAPE_AUTHZ_ENFORCE_MODULES` 重启即回 shadow。
整体：删除脚本与白名单文件，`git revert` authz 代码改动与留存回收循环。

## 验收映射

- AC-01 → 统一清单脚本 + `test_coverage_script_passes`、
  `test_coverage_script_separates_guard_layer`
- AC-02 → 启动摘要 + `test_startup_summary_reports_shadow_reason`
- AC-03 → `test_install_middleware_shadow_enforce_unavailable`（另保留 BFF 守卫用例
  `test_enforce_modules_deny_org_member_write`）
- AC-04 → `test_shadow_deny_writes_decision_log` + `test_prune_decisions_drops_only_expired_rows`
- AC-05 → `scripts/authz_capability_coverage.py`
- AC-06 → `pytest tests/authz -q`
