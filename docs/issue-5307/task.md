# Issue #5307 — 任务拆解

- [x] T1 权限契约收敛：确认会话 token 写白名单与拒绝清单（维持 403，方案 B）
- [x] T2 403 文案可执行化：`_governance_denied_detail()` 补允许/拒绝/降级字段
- [x] T3 回归测试：403 文案断言 + labels/assignee/milestone_id/里程碑创建端点 403 用例
- [x] T4 平台文档：`docs/openapi/10-git-repos.md` 写权限边界 + 里程碑只读入口
- [x] T5 实施记录：`docs/issue-5307/spec.md`、`plan.md`
- [ ] T6 跨仓：`grape-skills` / `grape-cli` 的 issue-cli 技能文档同步（清单见 `plan.md`）

## 验证

```bash
python3 -m pytest tests/api/test_tko_governance_deny.py -q
make lint
python3 scripts/check-arch.py
```