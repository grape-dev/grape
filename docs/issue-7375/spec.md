# Spec: Issue #7375 — runtime 凭据拒绝 burst 归因与撤销收口

> 与 Issue 评论中的 Spec Document 同源（issue agent 产出，评级 ready）；本文件为仓库内锚点。
> 目标分支：dev-liufei。

## Objective

把 runtime 凭据拒绝风暴（burst）从「不可归因、跨 master 重复上报、撤销后无收口」补强为：

1. 一条 burst ERROR 可定位到凭据与 worker（runtime_ids/engines/device_name/cred_hint/candidate_engines/credential）；
2. 凭据撤销（吊销=物理删除行）后，401 `not_found` 反查 insight 墓碑表 → `diag=revoked_deleted` 并带出凭据/设备；
3. 跨 master 去重：保留 (ip, hash8) 内存窗口抑制（10 分钟 1 条）+ 墓碑表 `last_burst_alarm_at` 持久抑制（同 hash 24h 全局 1 条）；
4. 撤销后收口：401 detail 携带结构化撤销信号（`credential_signal.code=credential_revoked_deleted` + credential_id），worker 识别后立即 retire（不等 5 轮）；控制台运行时候选区显示「需重新签发」待办。

## 硬约束（红线）

- **401 语义不变**：观测/墓碑/抑制任何失败不得改变 401 状态码与 message；所有墓碑读写 best-effort 静默失败。
- 墓碑表归 **insight 域**：`configs/table_ownership.json` 登记 + insight 域库注册式迁移；新表优先、不 ALTER 热表；SQLite/Postgres（MySQL）双后端兼容。
- revoke 主链路（吊销=删除）不受墓碑失败影响（best-effort，失败仅告警）。
- worker 端向后兼容：无信号时回退既有 5 轮兜底逻辑。

## Out of Scope

控制台 hash 反查入口、`grape runtime credential trace` 命令（后续拆单）；#6712 任务侧观测字段；旧 worker 远程强制停机；worker 多 master 轮询策略。

## Acceptance Criteria

- [ ] burst ERROR 含归因字段；墓碑命中 → diag=revoked_deleted（不再恒 unknown）；
- [ ] 同 hash+ip 10 分钟内 1 条 ERROR；同 hash 跨 master 24h 内 1 条聚合告警；
- [ ] 识别信号的 worker 1 个心跳周期内停止重试；旧 worker 5 轮兜底仍有效；
- [ ] 401 语义回归：`tests/runtime/test_issue_3878_credential_reject_observability.py` 全通过；
- [ ] 新增测试：墓碑写入与反查、跨 master 抑制（多连接模拟）、结构化信号触发立即 retire、revoke 主链路不受墓碑失败影响。
