# Issue #4963 Spec：branch-guard 依赖故障可恢复与受控降级

> 目标分支：`weekly-mys` | 优先级：P1 | 类型：bug（后台反馈 18652，同源 18653/18659）

## 目标

`grape git push` 的 pre-push branch-guard 在 kernel port `pipeline` 未绑定（守卫自身依赖故障）时：

1. 返回可机器判定的原因码，严格区分「基础设施依赖故障」与「真实分支 lease 校验失败」；
2. 错误信息包含可执行恢复指令与安全前提说明；
3. 受控降级默认 fail-closed，仅在安全前提（被推分支名与守卫锚点一致）下放行，并写审计；
4. 不改变真实校验失败（PR merged/closed、remote drift、branch_locked）的阻断语义。

## 现状（#4218 的剩余缺口）

- 已有 cannot-verify 默认阻断与 `BRANCH_GUARD_ALLOW_UNVERIFIED=1`，但错误只有文本，无原因码；
- 放行开关无条件生效，未校验分支可被放过；
- 放行只留一条 WARNING，缺少可追溯审计记录。

## 行为边界

| 异常类别 | 示例 | 原因码 | 策略 |
|---------|------|--------|------|
| 基础设施依赖故障 | kernel port `pipeline` 未绑定 | `guard_port_unbound` / `guard_dependency_unavailable` | 默认 fail-closed；显式开关 + 锚点一致时受控降级并审计 |
| 真实校验失败 | 租约被其它任务持有、PR merged/closed、远端漂移 | `guard_lease_rejected` 等既有 reason | fail-closed，语义不变 |

## 安全前提（锚点一致）

锚点 = `branch_guard_state` 中该 repo 已记录的同名 head_branch 状态（含非空 expected/pending sha）。
无锚点或分支名/锚点不匹配时，即使设置 `BRANCH_GUARD_ALLOW_UNVERIFIED=1` 也继续阻断，
并在阻断文案中写明未满足的安全前提原因。

## 验收标准

- [ ] 端口未绑定时返回 `reason_code` 且 `fault_class=infra_dependency`，与 `branch_locked`（`validation_failure`）可区分。
- [ ] 错误信息含原因码、恢复指引（重装/升级 worker）与安全前提说明。
- [ ] 受控降级仅在锚点一致时生效，并写审计（哈希链审计 + 结构化日志兜底）。
- [ ] 新增测试覆盖端口未绑定、真实冲突分类、无锚点/锚点不匹配阻断、锚点一致放行与审计。
- [ ] 既有 branch-guard / repogit / 工作区顺序测试通过。

## Out of Scope

- 不改变真实校验失败阻断语义。
- 不新增对外 CLI 子命令契约。
- 不处理 #4855 ImportError 根因。