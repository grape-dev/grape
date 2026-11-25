# Webhook token 轮换流程（Issue #3906）

平台侧 webhook 的 `token`（GitCode `X-GitCode-Token` / GitHub `X-Hub-Signature-256` /
`X-GitHub-Token`）必须与 `managed_repos` 记录的 `webhook_token` 完全一致，否则每次投递都被
`/webhook/gitcode` 的 `hmac.compare_digest` 判 403 拒绝、事件直接丢弃。轮换期最容易出的问题
不是「换错值」，而是**平台上留了两条 hook、只有一条指向当前 token**——另一条每次投递都贡献一条
`403 token mismatch`，日志噪声与信道丢事件同时出现（Issue #3906 现场：1h 148 条，占该仓投递 42%）。

## 一、轮换原则：先加新、后删旧

窗口期内平台上同时存在两条 hook 是允许的（同 URL、不同 token）：只有 token 与
`managed_repos.webhook_token` 一致的那条能落地，另一条被 403。**顺序必须是「先让两侧都认新值，
再删旧条目」**，反过来会先出现全量 403 的空窗。

| 步骤 | 动作 | 验收信号 |
|---|---|---|
| 1 | 生成新 token | — |
| 2 | 平台后台新增一条 hook（同 URL、token=新值），**不要删旧条目** | 平台上两条 hook 并存 |
| 3 | 把新 token 写入 Grape 侧：`managed_repos` 的 `webhook_token`（凭据单写 `grape_t_repo_credentials`，`cred_type='webhook'`），或走平台「全局 bot token 轮换」流程 | 部署生效后，投递日志 `token OK` 开始来自新 hook |
| 4 | 观察 15~30 分钟：`Webhook rejected: token mismatch for repo=<repo>` 应只剩**旧 hook** 的指纹 | `grape_webhook_rejected_total{reason="token_mismatch"}` 不再增长 |
| 5 | 平台后台删除旧 hook | 该仓拒绝归零 |
| 6 | 确认 `managed_repos.webhook_id` = 保留下来的那条 hook 的 id | 拒绝日志 `managed_hook=<id>` 与该 hook id 一致 |

## 二、怎么读拒绝日志（定位该删哪条）

```
Webhook rejected: token mismatch for repo=grape-dev/grape \
  expected=sha256:1a2b3c4d5e6f actual=sha256:9f8e7d6c5b4a \
  hook=absent managed_hook=123456 ip=121.36.87.186 xff=...
```

- `expected` = `managed_repos` 里配的 token 指纹；`actual` = 这次请求带的 token 指纹。
  **两者不同** = 平台上这条 hook 的 Secret 与 Grape 配置不一致（陈旧副本 / 刚换完一半）；
  **两者相同却仍被拒** = 不是 Secret 问题，查 `webhook_token` 取值路径（凭据单表 vs 旧列）。
- `hook=` 是请求侧 hook id（请求头优先、payload 兜底）；GitCode 多数投递不带头 → `absent`，
  此时用指纹区分不同 token 的 hook。
- `managed_hook=` 是平台记录的 hook id（`managed_repos.webhook_id`）——**这条要保留**，
  平台上同 URL 的其它 hook 条目都是待删候选。

## 三、回滚

1. 把 `managed_repos.webhook_token`（及其凭据行）改回旧值，或重新执行上表的步骤 2~3 用旧 token 新建一条；
2. 保留平台上仍然有效的那条 hook，删掉已失效的；
3. 回滚后用 `grape_webhook_rejected_total` 确认拒绝归零，不要只看日志抽样。

## 四、告警与巡检

- `GrapeWebhookRejected`：10 分钟内出现任何拒绝即告警（按 `provider` / `reason` 分派）。
- `GrapeWebhookRejectRatioHigh`：15 分钟内「拒绝条数 / 投递条数」> 5%（`increase` 计数口径）告警——
  单条拒绝可能只是抖动，持续高比率说明某仓一直在丢事件。
  ⚠️ 必须是计数口径：旧写法 `rate()` + `clamp_min(…, 1)` 的下限是每秒 1 次投递（3,600/h），
  353 投递/h + 148 拒绝/h 的现场会被稀释成 4.1%、永不触发；低样本仓由「15m 投递 ≥ 10 条」闸门抑制。
- 指标：`grape_webhook_deliveries_total{provider}`（分母）、
  `grape_webhook_rejected_total{provider,reason}`（枚举 `token_mismatch` /
  `signature_mismatch` / `missing_credentials` / `unmanaged`）。
- 规则文件：`deploy/alerts.yml`（`grape-business` 组）。

## 五、禁止事项

- 不要为「止住 403」直接删掉唯一的 hook：误删可用 hook 会让流水线整体停摆，而日志表现与当前几乎无异。
- 不要在平台上把同 URL 的 hook 配成两个 token 长期并存——这就是本 Issue 的现场。
- 不要把 token 明文写进 Issue / 评论 / 日志：诊断只用 `sha256:` 指纹与 hook id。
