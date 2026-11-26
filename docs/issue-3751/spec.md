# Issue #3751 需求文档（Spec）

> 来源：Issue #3751 正文（VOD Agent 收敛）+ issue agent 可开发性分析（评级 ready）
> + SRE Agent 现场核查（2026-11-25）：主机归属已定位，代码侧两项（聚合告警 / 拒绝日志字段）判定为真实缺口。
> 本 Issue 的代码交付范围 = SRE 结论里的「第 3、4 项」，主机下线与凭据吊销属云账号/管理端操作，不在代码范围。

## 1. 问题陈述

`runtime credential rejected: fp=sha256:... ip=124.243.148.211` 近 1 小时出现 48–52 次，
来源固定单 IP、单 token 前缀，约每 70 秒一次。已注册 runtime / 设备表中无该主机，
即「未注册（已下线/旧部署残留）worker 用失效 rta_ 凭据持续重试」。

当前代码侧两处缺口（SRE 已核对基线）：

1. **拒绝只是一行 WARNING**：鉴权层发生在 `src/domains/runtime/routes/runtime.py`，
   行里只有 `prefix` + `ip`，没有请求路径/方法/credential_id，无法区分是哪个动作被拒
   （claim / heartbeat / env / whoami）；且 `_require_credential_ctx`（whoami / env / sandbox 等
   路径的依赖）**401 完全不落日志**，服务端零痕迹。
2. **无聚合告警**：`obs_alert_rules` 只支持「平台单维 dim=global」与「按仓库维度」两类求值，
   而凭据拒绝没有任何仓库上下文，现有模型无法按 (凭据指纹, 来源 IP) 出维度 →
   长期静默重试只能靠人工 grep 日志发现。

## 2. 期望行为

### In Scope
1. **拒绝日志补字段**：`path` / `method` / `cred_id` / `status`（行存在但非 active 时输出
   `cred_id=<id> status=<status>`；行不存在时 `cred_id=- status=none`），并统一用
   `fp=sha256:<12>` 指纹替代明文前缀（#860 脱敏口径，#3750 已落地的唯一指纹实现）。
   `_require_credential_ctx` 的 401 补同口径日志。
2. **拒绝事实落库** `grape_t_obs_runtime_credential_rejects`：每次 401 落一行
   （`token_fp` / `ip` / `method` / `path` / `reason` / `credential_id` / `credential_status` /
   `created_at`），支撑窗口计数与「是哪个残留 worker / 哪份失效凭据在重试」反查。
   写入走有界队列 + daemon 线程（#3750 同一写线程实现），**任何异常都不影响 401 返回**。
   `ip` 截断到 64 字符；同一 `(token_fp, ip)` 每 60s 最多落 1 行（其余只推进计数器），
   WARNING 同维度同窗口降采样——未认证请求公网可达，行数/日志量/单行体积不能由请求方放大。
3. **聚合告警**：平台规则求值扩展为「每维一条事件」，指标
   `runtime_credential_rejected` 按 `(token_fp, ip)` 维度记账；种子规则
   `runtime_credential_rejected_repeat`：`gt 5` / `window_sec=600` / `level=platform` /
   `warning`，阈值走既有 `grape obs alert rule threshold` 可配。
   拒绝停掉后指标归 0 → 已 firing 的事件转 `resolved`（维度存在期 30 分钟 > 统计窗口 10 分钟）；
   每规则每轮维度上限 200（按计数 top-N，超限折叠为一条稳定键 `dim:folded` 事件，折叠数记入正文），
   本轮未出现的开放维度做 `resolved` 兜底（滑出存在期 / 被折叠不再永久 firing）。
4. **外层 Prometheus 信号**：计数器 `grape_runtime_credential_reject_by_reason_total{reason}`（只按
   `bad_prefix/not_found/inactive` 三维，**不**按指纹/IP 打标签，避免恶意随机 token 造成
   基数爆炸），`deploy/alerts.yml` 新增 `GrapeRuntimeCredentialRejectByReason`（10 分钟 > 5 次，与种子规则同口径）。

### Out of Scope
- 不停旧主机进程、不清理镜像/配置中的明文 token、不删/吊销凭据（云账号与管理端权限操作）。
- 不改鉴权判定（401 语义、`compare_digest`、token_hash 索引查询方式不变）。
- 不做拒绝 IP 黑名单/限流（本 Issue 只做观测，阻断策略另行评估）。
- 不引入按 (指纹, IP) 的 Prometheus 标签（基数风险，见 §2.4）。

## 3. 验收标准

- [ ] 401 WARNING 含 `path` / `method` / `cred_id` / `status` / `ip`，且**不含**任何长度的明文 token 前缀
- [ ] `_require_credential_ctx` 的 401 有同口径 WARNING（whoami/env/sandbox 路径被拒不静默）
- [ ] 每次 401 落一条 `grape_t_obs_runtime_credential_rejects`；写库异常/队满不影响 401 返回（有界队列丢弃并计数）
- [ ] 同 `(token_fp, ip)` 10 分钟内 > 5 次 → `firing`（`warning`, `level=platform`,
      `dim_key=cred:<fp>@ip:<ip>`）；不同 IP / 不同指纹各自独立；停掉后 → `resolved`
- [ ] 种子规则幂等 seed，阈值可通过既有 API 调整
- [ ] `promtool check rules deploy/alerts.yml` 通过（若本地无 promtool 则用 YAML 结构用例守护）
- [ ] 新增用例覆盖上述行为；存量用例（#3750 / #3897 / obs_alerts / 表归属 / 架构门禁）全绿

## 4. 关键设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 维度键 | `cred:<sha256:12>@ip:<ip>` | 拒绝发生在鉴权层、无仓库上下文；指纹+IP 正是 SRE 定位残留 worker 的最小维度 |
| 存指纹不存前缀 | `sha256:<12>`（复用 #3750 唯一实现） | 明文前缀即使只有 10 字符也是凭据材料；指纹可精确分组且不可逆（#860 口径） |
| 拒绝事实载体 | 新建 `grape_t_obs_runtime_credential_rejects`（归 insight） | `obs_log` 文本检索无法高效窗口计数；与 `obs_webhook_rejects` 同族 |
| 写线程 | 抽 `bounded_writer.BoundedRowWriter` 复用 | 第三份「有界队列 + daemon 攒批」副本会分叉；#3750 行为不变 |
| 平台规则求值 | 平台级规则支持「每维一条事件」 | 现有模型只有单维 global，无法按 (指纹, IP) 出事件；不改 user 维度语义 |
| 存在期 | 30 分钟（> 10 分钟统计窗口） | 拒绝归零后维度仍在，事件才能走到 `resolved`（#3750 同坑） |
| Prometheus 标签 | 只按 reason 三维 | 指纹/IP 标签可被随机 token 打爆基数 |

## 5. 影响面

| 模块 | 改动类型 |
|------|---------|
| `src/domains/insight/schema_ddl.py` + `src/api/db_setup.py` + `configs/table_ownership.json` | 新表 DDL / 建表登记 / 归属 + 两列索引 |
| `src/domains/insight/observability/bounded_writer.py` | 新增：有界队列 + daemon 攒批落库唯一实现 |
| `src/domains/insight/observability/runtime_credential_rejects.py` | 新增：指纹/维度键/写入/窗口计数/留存清理 |
| `src/domains/insight/observability/webhook_rejects.py` | 改用共用写线程实现（公开 API 不变） |
| `src/domains/insight/public/__init__.py` | 对外暴露 `record_runtime_credential_reject` |
| `src/domains/runtime/routes/runtime.py` | 两条鉴权 401 路径补日志字段 + 落拒绝事实 |
| `src/domains/insight/observability/alerts.py` | 平台规则「每维一条事件」+ 指标 + 种子规则 |
| `src/domains/insight/observability/__init__.py` | Prometheus 计数器 `grape_runtime_credential_reject_by_reason_total` |
| `deploy/alerts.yml` | 新增 `GrapeRuntimeCredentialRejectByReason` |
| `src/api/main.py` / `src/api/server_tasks.py` | 留存清理挂点 |
| `tests/insight/`、`tests/runtime/`、`tests/deploy/` | 新增用例 |