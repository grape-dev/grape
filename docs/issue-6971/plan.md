# Plan: Issue #6971 — 对账从 only-add 改为收敛与差异报告（REQ-02）

> 交付基线：dev-ch@c799cbd4 | 对应 Spec：`docs/issue-6971/spec.md`

## 任务类型与复杂度

- 类型：feature（authz 对账语义收敛 + 运维 CLI）
- 复杂度：中等（单脚本 + 一个 authz 模块 + 单测；无 schema/DDL 变更、无外部服务集成）
- 判据：改 2 个源文件 + 1 个测试文件，新增 1 组用例；不改既有 `service.grant/revoke` 签名。

## 改动分解（原子提交）

1. `feat: #6971` 抽出「业务事实 → 唯一组织角色」收敛语义
   - `src/domains/authz/membership_sync.py`：新增纯函数 `plan_converge(current_codes, bundle)`
     返回「先授后撤、目标角色去重、其余组织角色撤销」的操作序列；新增 `converge_role`
     执行并识别 `LAST_OWNER_PROTECTED`。
   - `sync_owner` / `sync_member` 改为调用 `converge_role`，即时同步与对账共用同一语义；
     签名与 best-effort 失败日志不变。

2. `feat: #6971` 对账 CLI 增加差异报告、显式收敛与可恢复备份
   - `scripts/authz_reconcile.py`：
     - 默认 / `--diff` 只读产出差异（`add`/`remove` + scope/subject/bundle）；
     - `--apply-full` 显式收敛，写前必须成功写 `--backup-out`，否则退出码 20；
     - `--report-out` 输出报告；`--restore-from` 按备份重授业务组织角色；
     - `--backup-out` 改为受影响 scope 的 active 绑定快照（可恢复 JSON）；
     - 退出码 0/2/10/20；`--only-add --apply`、`--apply` 旧语义保留。
   - 收敛范围仅 `org:<id>` 的三类业务 bundle；自定义角色与 `org:<id>/repo:*` 不动。

3. `test: #6971` 对账收敛回归用例
   - `tests/authz/test_authz_reconcile.py`：AC-01 漂移收敛、AC-02 自定义/repo 保留、
     AC-03 幂等、AC-04 last-owner、AC-05 备份前置与恢复、配置缺失退出码。

## 验证命令

```bash
python3 -m pytest tests/authz -q
python3 -m pytest tests/authz/test_authz_reconcile.py tests/authz/test_authz_membership_sync.py -q
python3 scripts/check-arch.py
python3 "{{SKILL_DIR}}/scripts/standards_check.py" --files /tmp/f.txt --diff /tmp/f.patch
python3 "{{SKILL_DIR}}/scripts/user_domain_check.py" --files /tmp/f.txt --diff /tmp/f.patch
```

## 依赖与顺序

`membership_sync.plan_converge/converge_role`（语义）→ 对账 CLI 复用同一语义产出 diff 与写入 →
回归用例。任一步失败只回退该步，不改既有调用方契约。

## 风险控制

- 收敛误删：scope + bundle 双重过滤；AC-02 锁自定义与 repo scope 不被触碰。
- 备份不可恢复：快照存 active 绑定（subject/scope/bundle/exclusions/valid_until）；
  `_restore` 校验格式，非法退出码 20。
- last-owner：先授后撤 + 预判与 `service.revoke` 双层保护；部分拒绝退出码 10。
- 并发 cron：按 subject×scope 收敛、重复 active 去重，保证幂等。