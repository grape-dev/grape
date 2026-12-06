# Task: Issue #5986 — 分支守卫 cannot-verify 降级

- [x] T1 `_unverified_lease` 改为降级放行并输出 `guard_unverified_degraded`
- [x] T2 `hook_main` 顶层 `PortNotBound` 先自动装配再降级放行
- [x] T3 真实租约冲突/远端漂移日志补 `reason=branch_lease_rejected` 分类
- [x] T4 新增三类回归：port 未绑定 / 已绑定无租约 / 租约冲突
- [x] T5 调整 #4218 旧 fail-closed 断言以匹配 #5986 语义
- [x] T6 回归测试 + `make lint` + `scripts/check-arch.py` 通过
- [x] T7 自审查（5 轴 + pre-pr 增量检查）
- [ ] T8 推送分支、创建 PR、Issue 评论告知
- [ ] T9 A2A 通知 QA 审查