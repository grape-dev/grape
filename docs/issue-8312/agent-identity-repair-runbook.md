# Agent 身份存量修复 Runbook（Issue #8312）

## 目的

修复 path B 个人托管仓里 Agent 评论/执行冒用仓库 owner 身份的问题：
把 `host_user_id > 0` 且缺仓库级 bot 凭据的存量托管仓补齐 `grape_bot` 维护者权限并落仓库级 bot 凭据。

## 入口

统一使用运维脚本 `scripts/agent_identity_repair.py`（无 HTTP 端点）：

```bash
# 1) 盘点存量待修复仓
python3 scripts/agent_identity_repair.py inventory --provider gitcode
make agent-identity-inventory PROVIDER=gitcode

# 2) 预览批量修复（默认 dry-run，不写库）
python3 scripts/agent_identity_repair.py repair --provider gitcode

# 3) 正式执行（必须带操作人，批次按平台单飞并等待完成）
python3 scripts/agent_identity_repair.py repair --provider gitcode --execute --actor-user-id 1
make agent-identity-repair PROVIDER=gitcode EXECUTE=1 ACTOR=1

# 4) 查看补不齐被阻断的仓库（管理台 /repos/managed 的 agent_identity 字段也会展示 blocked）
python3 scripts/agent_identity_repair.py blocked --provider gitcode
```

## 调度建议

可放入 crontab 定期盘点/巡检（示例：每天 03:30 盘点、每周日 04:00 执行一次补齐）：

```cron
30 3 * * * cd /opt/grape && python3 scripts/agent_identity_repair.py inventory --provider gitcode >> /var/log/grape-identity-inventory.log 2>&1
0 4 * * 0 cd /opt/grape && python3 scripts/agent_identity_repair.py repair --provider gitcode --execute --actor-user-id 1 >> /var/log/grape-identity-repair.log 2>&1
```

## 失败排查

- 批量里 `fallback` 的仓库进入 blocked 清单（`path_b_blocked_repos_<provider>` meta），脚本 `blocked` 可查。
- blocked 原因 `permission_probe_failed` / `invite_failed` / `insufficient_permission`：确认 `grape_bot` 在平台是否为有效账号、是否被平台禁止加协作；修复后重跑 `repair --execute`。
- 有全局 bot 配置但仓库补不齐时，Agent 写操作保持显式阻断（409 `bot_permission_required`），不会回落 owner token。
