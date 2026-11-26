# Issue #4218 方案设计

## 设计要点

1. **异常分类**：`_unverified_port_name(exc)` 判定 `PortNotBound`（含被包装的
   `kernel port '<name>' is not bound` 文案），返回缺失 port 名，其余异常仍按原有
   fail-open 语义处理。
2. **钩子端口自愈**：`_ensure_guard_ports_bound()` 在钩子进程内惰性调用
   `src/api/contracts_wiring.ensure_bound()`（只登记惰性 loader，不立刻导入域栈），
   `PortNotBound` 命中时自愈一次并重试租约获取；成功则正常持租约。
3. **cannot-verify 默认阻断**：自愈失败时 `acquire_branch_lease` 返回
   `{"ok": False, "reason": "guard_unverified", "port": <name>, "message": ...}`，
   `_hook_main` 据此 `_block` + `return 1`；文案含原因、缺失 port 名、重装/升级
   worker 包指引与显式放行方式。
4. **显式放行**：`BRANCH_GUARD_ALLOW_UNVERIFIED=1`（或 true/yes/on）时按无租约降级
   放行（`degraded=True, reason=guard_unverified_allowed`），stderr 告警同口径提示。
5. **顶层兜底分层**：`hook_main` 捕获 `PortNotBound` 时默认 `return 1`（显式放行则
   `return 0` + 告警），其它异常维持 fail-open（缺失 lock 模块等历史契约不回退）。
6. **模板版本**：`HOOK_TEMPLATE_VERSION` 2028-09 → 2028-10，存量 worktree 钩子升级。

## 风险与缓解

- 误伤正常 push：仅 cannot-verify 生效，且先尝试进程内自愈；显式放行开关可应急。
- 自愈引入重量级导入：`bind_all` 只登记惰性 loader，域模块在真正调用时才加载。
- 存量钩子不升级：递增模板版本指纹，安装时自动重写。