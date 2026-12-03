# Task — Issue #5464

- [x] 定位根因：解绑残留仓库级凭据 → 重托管命中 `source=rc` 跳过 bot 邀请 → 建 webhook 403。
- [x] 解绑清理仓库级 bot/webhook 凭据（`grape_t_repo_credentials`）。
- [x] 解绑远端 webhook 删除改为多令牌候选 + 404 幂等；失败保留托管行并显式报错。
- [x] 重托管残留 webhook 复用/重建决策（`_existing_webhook_decision`）。
- [x] 托管失败错误分层：权限 403 可操作 / 暂时性 502 可重试。
- [x] 新增测试 `tests/mgmt/test_issue_5464_rehost_after_unbind.py`（覆盖主题：解绑凭据清理 / 重托管残留 / 修复托管 / rc 三态自愈 / 错误分层与 404 幂等 / 审计留痕 / host_repo 级联动）。
- [x] 回归：同区 host/repo 套件与父提交 `b26ff1f9` 对照无新增红（存量 9 条与基线一致）；`check-arch` PASS、undefined-names / duplicate-defs / F811 ratchet 无新增。
