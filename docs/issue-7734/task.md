# Issue #7734 任务拆解

1. 新增 `src/kernel/hook_deps.py` 单源常量并在 `branch_guard` 复用/兜底。
2. 扩展 `worker_package.WORKER_REQUIRED_IMPORTS` 与新增 `_verify_hook_dep_closure`，
   在 `build_package` 默认清单出厂前执行 import 冒烟。
3. 依赖缺失处置补齐缺失文件定位与修复提示，保持阻断语义。
4. 新增回归测试：单源、清单覆盖、归档成员、冒烟通过/缺失拒绝、依赖缺失/完整。
5. 运行相关测试、架构检查与 lint，提交并创建 PR、通知 QA。