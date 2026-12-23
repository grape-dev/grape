# Issue #7734 方案设计

## 落点

- `src/kernel/hook_deps.py`：`HOOK_DEP_MODULES` kernel 单源，供 `worker_package` 与
  `branch_guard` 共用；kernel 不 import domains，满足架构 R1。
- `src/domains/runtime/engine/branch_guard.py`：同源 re-export（残缺树缺该文件时回退
  字面量，保证自检仍报告缺失项）；依赖缺失告警补充缺失文件路径。
- `src/kernel/worker_package.py`：
  - `WORKER_REQUIRED_IMPORTS` 展开 `*HOOK_DEP_MODULES`，清单覆盖校验自动纳入守卫依赖；
  - 新增 `_verify_hook_dep_closure`：解出包内 `src/` 后用 `python -I` 逐项 import
    `HOOK_DEP_MODULES`，失败抛错中止构建；
  - `build_package` 在默认清单且启用清单校验时、出厂前调用上述冒烟；异常走既有清理路径。
- 回归测试：`tests/runtime/test_issue_7734_worker_guard_deps.py` 覆盖单源、清单覆盖、
  冒烟通过/拒坏包、依赖缺失阻断定位、依赖完整放行；既有 `test_build_package_contents`
  补充 session_manager 归档成员断言。

## 兼容性

- 冒烟与 `assert_worker_import_coverage` 同口径仅对默认清单生效，临时替换最小清单的
  构建用例不受影响；显式 `validate_manifest=False` 可关闭。
- 告警仍不回传原始 ImportError 文案，模块名只以文件路径形式进入 stderr，canonical
  模块名保留在日志/审计中。
- 不新增启动预检入口，不改变租约/漂移判定算法与 `--no-verify` 语义。