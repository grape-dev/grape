# Spec: Issue #7120 — 同 Issue 并发 coding 会话缺互斥提示

> 目标基线：`weekly-mys`（派发快照 `target_base_sha=8b56ca923795d9c4b9e1a19d1d9b143cf81795a2`）

## 目标

同一 Issue 存在在途编码会话时，再次派发编码任务必须被互斥拦截，或收到带在途
task id / 分支的明确提示；下游 push 前以派发快照校验交付分支基线，消除分叉覆盖。

## 现状

- 派发入口的 Issue 粒度在途互斥只覆盖 `issue` 节点（`find_inflight_issue_node`
  固定 `agent_type='issue'`）。`coding` 节点的补漏查询缺失：排队中的编码事件
  不占阶段守卫（`append_queued_a2a_event` 不抢 `event_active_guard`），此时再来一条
  非排队编码派发会通过阶段守卫，落成第二条编码事件，排队事件 drain 后形成两个
  编码会话并行。
- 拦截响应只回 `existing_seq` 与阶段键，不含在途会话的 task id / 分支。

## 期望

1. 目标为 `coding` 时，同 Issue 任意场景存在在途（running/dispatched/queued）编码
   事件即拒绝新派发；`queue=true` 同样不得入队（入队等于再落一条在途编码事件）。
2. 拦截响应携带在途会话的 task id 与分支，供调用方与用户识别重复会话。
3. pre-push 以派发快照 `GRAPE_TARGET_BASE_SHA` 校验交付分支是否仍包含该基线；
   不包含则阻断并提示按快照 rebase，防止基于分叉基线覆盖远端。

## 基线纪律

- 落点二判定**只取快照**，不查实时 tip：快照不变时同一交付分支的判定结果恒定，
  不因目标分支推进反复置 false（#5514 的失配/重派语义在派发与合入路径已承担）。
- 快照对象本地缺失或判定不可得 → 守卫 fail-open 并结构化告警，不吞掉正常交付。

## 验收标准

- [ ] 同 Issue 存在在途（含 queued）编码事件时再次派发被拦截，响应/审计含在途
      task id 与分支；
- [ ] 并发/排队场景不再产生第二个编码会话；
- [ ] 交付分支不含派发快照基线时 push 被阻断；包含快照则放行，且不随基线推进翻转。