# Issue #3906 需求文档（Spec 摘要）

> 完整 Spec 由 Issue Agent 发布在 Issue #3906 评论（`📋 Spec Document`）。本文件为 Coding 侧的
> 落地摘要与验收映射，避免与上游文档分叉。

## 要解决的问题

`grape-dev/grape` 的 GitCode 项目侧残留第二条 webhook（陈旧 token），每次投递必被
`/webhook/gitcode` 的 `hmac.compare_digest` 拒绝：1 小时 148 条 `403 token mismatch`
（占该仓投递 42%），24 小时 1,751 条。被拒投递**只留一行 WARNING**——没有指标、没有告警，
运维只能人工翻 Loki；且日志只能定位到仓库，定位不到 hook 条目。

## 目标

1. 拒绝日志可直接定位 hook（请求侧 hook id + 平台记录的 `managed_hook` id + token 指纹，全部脱敏）；
2. webhook 投递 / 被拒进入指标，可算「被拒 / 总投递」比率；
3. 拒绝出现即告警、比率 > 5% 告警；
4. token 轮换流程落库（双 token 并存窗口期的操作顺序）；
5. GitCode 后台删陈旧 hook 属维护者运维动作，与代码项分开验收。

## 验收标准

- [x] 拒绝日志含 `hook=`（请求头/payload，缺失 `absent`）与 `managed_hook=`（`managed_repos.webhook_id`）、token 指纹；不含 token 明文
- [x] `grape_webhook_deliveries_total{provider}` / `grape_webhook_rejected_total{provider,reason}` 在 `/metrics` 可见并随投递/拒绝递增
- [x] `deploy/alerts.yml` 新增 `GrapeWebhookRejected`（窗口内出现任何拒绝即报，按 provider/reason 分派）、
      `GrapeWebhookRejectRatioHigh`（15m 窗口 拒绝条数/投递条数 > 5%，`increase` 计数口径 + 投递 `>= 10` 条闸门，`for: 15m`）
- [x] `docs/issue-3906/webhook-token-rotation.md` 落库
- [x] 单测覆盖：指纹不可逆、hook id 取值优先级、指标按 provider/reason 递增、告警规则存在
- [ ] 运维侧（维护者执行）：删除陈旧 hook 后该仓 `token mismatch` 归零 —— 独立验收
