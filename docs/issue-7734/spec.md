# Issue #7734 需求文档：worker 发行包守卫依赖完整性与构建期 import 冒烟

## 目标

消除 worker 发行包缺少分支守卫依赖（`src/kernel/lock.py`、`src/kernel/session_manager.py`）
导致的预推守卫依赖缺失风险，确保 `grape git push` 预推守卫在依赖完整时真实执行
租约/漂移校验，依赖缺失时显式阻断并给出可定位的修复指引。

## 现状

- `branch_guard.HOOK_DEP_MODULES` 为守卫运行期自检依赖清单，已走 canonical
  `src.kernel.lock` / `src.kernel.session_manager`；依赖缺失保持 fail-closed。
- `src/kernel/worker_package.py` 的 `MANIFEST` 以 `src/kernel/` 整目录覆盖依赖文件，
  但 `WORKER_REQUIRED_IMPORTS` 尚未纳入 `HOOK_DEP_MODULES`，构建期缺少针对包内
  守卫依赖的 import 冒烟；既有回归只断言了 `lock.py` 归档成员，未覆盖
  `session_manager.py`。
- 守卫依赖缺失的 stderr 告警未指出具体缺失文件，仅日志含模块名。

## 范围

1. 守卫依赖清单在 kernel 单源化，`branch_guard` 同源复用，避免 kernel→domains 跨层导入。
2. `WORKER_REQUIRED_IMPORTS` 覆盖 `HOOK_DEP_MODULES`；打包期 `assert_worker_import_coverage`
   对清单缺项 fail-fast。
3. 默认清单构建在产物出厂前增加 import 冒烟：解出包内 `src/` 树，用隔离解释器逐项导入
   `HOOK_DEP_MODULES`，缺失即中止构建且不落盘坏包。
4. 守卫依赖缺失告警补充缺失文件定位与可操作修复路径，保持显式阻断语义。
5. 补齐依赖缺失与依赖完整两类回归用例及归档成员断言。

## 不做

- #7649 的网关路由修复与历史事件回填；
- 新建与既有 fail-closed 并行的 worker 启动预检入口；
- 租约/漂移判定算法改动；
- 提供绕过守卫的开关。

## 验收标准

- worker 发行包内含 `src/kernel/lock.py`、`src/kernel/session_manager.py`，安装后均可 import；
- 构建期 import 冒烟对缺失守卫依赖失败，坏包不替换缓存；
- 依赖缺失时阻断推送并输出缺失文件定位与修复路径；依赖完整时守卫正常执行租约/漂移校验；
- 新增回归测试与现有相关测试通过。