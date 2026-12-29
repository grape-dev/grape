# Issue #8275 — 分支守卫入口日志噪声收敛

## 目标
`grape git push/pull` 的分支守卫入口在常规 `guard=passed` 场景下不再向 stderr 输出平台内部 INFO/WARNING 日志；守卫结论、阻断结论与 fail-open 告警保持可见，平台日志仍落日志文件留痕。

## 范围
- In：`src/domains/runtime/engine/branch_guard.py` 两套 hook 入口模板统一设置安静日志环境；`src/kernel/config.py` 日志初始化消费 `GRAPE_LOG_QUIET` / `GRAPE_LOG_STDERR_LEVEL`；stderr 边界回归测试。
- Out：不改分支守卫判定、租约、基线保护、退出码与 git 原生输出；不改变非守卫入口服务进程的默认日志行为。

## 设计
- 入口模板在加载守卫模块前设置 `GRAPE_LOG_QUIET=1`（`GRAPE_LOG_STDERR_LEVEL` 非空时不强制安静）。
- `config.py` 在安静模式下将 stderr StreamHandler 级别提升至 ERROR，`GRAPE_LOG_STDERR_LEVEL` 显式覆盖 stderr 级别；文件日志 handler 级别保持 `LOG_LEVEL`，平台日志继续落盘。
- 平台自身 `_warn_stderr` 降级提示在安静且 stderr 级别高于 WARNING 时抑制；守卫结论与 fail-open 告警走 `sys.stderr.write` 保持原样。
- 不修改 session_manager / contracts_wiring 等模块的初始化语义，通过统一 stderr handler 级别覆盖导入链 INFO/WARNING 日志。
- `HOOK_TEMPLATE_VERSION` 随 hook 模板内容变更递增至 `2028-19`，使存量 `2028-18` hook 被重写升级并注入安静日志开关；回归套件登记进 CI `lint.yml`。

## 验收
- [x] `guard=passed` 场景下 stderr 无 `schema self-check`、`grape_accounts table not yet created`、`port candidate ... failed to load` 等内部日志。
- [x] `GRAPE_LOG_STDERR_LEVEL` 可显式覆盖安静模式下的 stderr 级别。
- [x] fail-open 告警与守卫结论保持可见，ERROR 日志不被误抑制。
- [x] 新增回归测试覆盖配置读取、导入链静默、两套入口模板与 fail-open 输出边界。
- [x] 存量 `2028-18` pre-push hook 因版本常量递增被重写升级，重写后携带安静日志开关。
- [x] 新增回归套件已登记到 CI `lint.yml`。
