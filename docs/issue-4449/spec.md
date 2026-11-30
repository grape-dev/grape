# Spec: Issue #4449 — 云沙箱建箱容量类失败（130597）退避重试与容量预检

> 来源：Issue #4449 Spec Document（issue agent 评审评论，评级 ready）。
> 本文件为开发侧落地摘要，验收口径以 Issue Spec 为准。

## 目标
- 云沙箱 provider（现网实例此处脱敏）建箱阶段遇 CubeMaster `130597 / no more resource` 瞬时容量不足时，
  按 reason 归类为可重试并退避重试，而不是把任务直接判 failed。
- 建箱前用已有 `get_provider_active_sandboxes` 做容量预检，超限排队而非建箱失败。
- 按 reason 维度产出建箱失败/重试指标与告警（5 分钟 ≥2 次，阈值可配置）。

## 范围
- In：
  - 新增建箱异常 reason 分类（`no_more_resource` / `quota_exceeded` 可重试；`user_config` / `other` 不可重试）。
  - 可重试 reason 按 5s/15s/45s（≤3 次）退避并回队，重试期间任务不 failed、不占 worker。
  - 耗尽 → `retry_exhausted` 终态结论 + 告警日志签名。
  - 容量预检超限 → 任务回 queued 等待，不计 `sandbox_setup_failed` 指标。
  - `sandbox_setup_failed{reason,provider}`、`sandbox_setup_retry_total{reason}` 指标落结构化记录并可查询。
  - 告警规则 `sandbox_setup_failed`（5min ≥2，阈值可配置）+ `sandbox_setup_retry_exhausted`。
- Out：`#4447` 的 sandbox-status 422 修复本身；平台侧配额扩容；执行阶段流式失败分类。

## 关键设计值登记

| 项 | 值 |
|---|---|
| 退避梯度 | 5s / 15s / 45s（≤3 次）——Issue #4449 正文明确业务要求 |
| 告警窗口/阈值 | 300s 内 ≥2 次——同 Issue 正文「5 分钟 ≥2 次」 |
| 预检 max 兜底（临时默认） | `SANDBOX_PRECHECK_DEFAULT_MAX`，默认 10（env 可覆盖；rationale：仅作 max_sandboxes 脏值/缺失兜底，不能当「恒满」否则无限排队；<undecided: 需 provider 配额分布测量>） |

## 验收（Issue 口径）
- [ ] 构造 130597：任务不直接 failed，按 5s/15s/45s 退避重试；耗尽后 `retry_exhausted` + 告警。
- [ ] 构造非容量类建箱错误（模板不存在/凭据缺失）：不重试、直接 failed，reason=`user_config`。
- [ ] 重试调度期间任务不为 failed（回队后 status=queued），日志/记录可见 reason 与重试次数。
- [ ] `sandbox_setup_failed` 按 reason/provider 可查；5 分钟 ≥2 阈值可配置并可触发告警。
- [ ] 容量预检超限：任务回队，不发起建箱、不产生 `sandbox_setup_failed` 误报。
- [ ] 回归：engine-probe 批内 130597 退避（3/8/15，≤3 次）行为不变，无退避叠加。
- [ ] 现有测试通过；新增用例覆盖分类、退避重试、耗尽终态、预检排队。