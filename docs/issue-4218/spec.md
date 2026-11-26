# Issue #4218 Spec：branch guard 在 kernel port 未绑定时不再静默 fail-open

> 目标分支：`weekly-13-zj` | 优先级：P1 | 类型：bug（user feedback 13669）

## 目标

`grape git push` 的 pre-push 分支守卫在**守卫自身依赖不可用**（kernel port 未绑定，
`PortNotBound`）时，不再只打一条 WARNING 就放行；默认 fail-closed 阻断并给出原因 /
缺失 port 名 / 恢复指引，或经显式环境变量确认后放行。同时排查并修复 kernel port
未绑定的根因。

## 根因

pre-push 钩子是**独立 Python 进程**，不经过进程启动装配（`src/api/contracts_wiring.bind_all`）。
`src.kernel.lock` 抢锁经 `pipeline` 端口调用域原语，钩子进程内端口未绑定 →
`acquire_lock` 抛 `PortNotBound`；该异常穿透到 `hook_main` 顶层兜底被当作「守卫自身异常」
fail-open，只在 stderr 留一条 WARNING，分支租约 / 漂移校验全部跳过。

## 行为边界

| 异常类别 | 示例 | 策略 |
|---------|------|------|
| 判断结果类 | 远端 ls-remote / PR 查询抖动、状态表缺表 | fail-open + 告警（不误伤正常交付） |
| 守卫自身依赖不可用（cannot-verify） | `PortNotBound`（kernel port 未绑定） | 默认 fail-closed；`BRANCH_GUARD_ALLOW_UNVERIFIED=1` 显式放行 |
| 真实违规 | PR 已 merged/closed、远端漂移、租约争用 | fail-closed 阻断（不回退） |

## 范围

### In Scope

- `src/domains/runtime/engine/branch_guard.py`：异常分层、cannot-verify 阻断、
  钩子进程内端口自愈、告警文案、模板版本递增。
- `src/kernel/ports/_base.py`：只读确认 `PortNotBound` 语义与 port 名。
- `tests/test_issue_2028_branch_guard_fail_open.py`：新增回归。

### Out of Scope

- 守卫架构重写、PR/租约查询业务逻辑、管理台/前端、grape-cli。

## 验收标准

- [ ] kernel port 未绑定场景下 push 不再静默 fail-open：默认阻断并给出可操作提示，
      或 `BRANCH_GUARD_ALLOW_UNVERIFIED=1` 显式放行。
- [ ] 阻断 / WARNING 文案包含原因、缺失 port 名与恢复指引（重装/升级 worker 包）。
- [ ] 钩子进程内可自愈完成端口装配并重试，正常 push 不受影响。
- [ ] 既有正常路径与既有 fail-closed（merged/closed、漂移、租约争用）不回退。
- [ ] 回归测试通过。