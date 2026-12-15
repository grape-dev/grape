# Task: Issue #6971 — 实现任务拆解

| # | 任务 | 文件 | 完成判据 | 状态 |
|---|------|------|---------|------|
| T1 | 收敛语义纯函数 | `src/domains/authz/membership_sync.py` | `plan_converge` 产出先授后撤、去重、其余撤销序列 | done |
| T2 | 即时同步共用语义 | `src/domains/authz/membership_sync.py` | `sync_owner`/`sync_member` 走 `converge_role`，签名不变 | done |
| T3 | 差异报告与只读默认 | `scripts/authz_reconcile.py` | 默认/`--diff` 只读；报告含 add/remove + scope/subject/bundle | done |
| T4 | 显式收敛与备份前置 | `scripts/authz_reconcile.py` | `--apply-full` 缺/写失败 `--backup-out` → 退出码 20，不写库 | done |
| T5 | 可恢复备份与恢复 | `scripts/authz_reconcile.py` | 快照存 active 绑定；`--restore-from` 后 `--diff` 为空 | done |
| T6 | 退出码约定 | `scripts/authz_reconcile.py` | 0/2/10/20 可识别；last-owner → 10 且不删 | done |
| T7 | 收敛范围守卫 | `scripts/authz_reconcile.py` | 仅三类 org bundle、仅 `org:<id>` scope；自定义/repo 不动 | done |
| T8 | 回归用例 | `tests/authz/test_authz_reconcile.py` | AC-01~05 + 配置缺失用例全绿 | done |
| T9 | 回归与门禁 | — | `pytest tests/authz -q`、check-arch、standards/user-domain 检查通过 | done |
| T10 | 交接 | — | PR + Issue 评论 + A2A qa | done |