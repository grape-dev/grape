# Spec: Issue #6540 — QA 同 head 判重区分「仅评论/登记类整改」并附 force 指引

> Target branch: `weekly-mys` | Developability: ready（沿用 Issue Agent Spec，评论 id 208684061）

## Objective

A2A 派发到 `qa` 的同 head 幂等判重区分「真实重复审查」与「head 未变、仅评论/登记类
整改的回推复审」。合法复审一次派发成功；维持拒绝时，`qa_review_same_head_duplicate`
响应给出可执行的 `force:true` 指引（字段名 + 示例 + 判重原因）。

## Scope

### In Scope
- `qa_review_dispatch_guard.evaluate_qa_review_dispatch`：同 head 命中已完成结论时，
  结合交办 context 识别「仅评论/登记类整改、未改代码」→ 放行并留痕。
- `a2a_dispatch_idempotency`：新增整改语义识别与结构化 force 指引（复用既有
  followup 语义标记与 force 指引/留痕模式）。
- `webhook` QA 复审跳过响应：附 `force` 对象（字段名 / 放置位置 / 示例 / 命令 /
  判重原因 / 合规边界）。
- 单测与文档（`docs/openapi/12-a2a.md`）。

### Out of Scope
- 幂等四元组、去重窗口与轮次机制本身。
- QA 审查执行侧（`review_anchor.py` 锚点漂移）。
- CLI 客户端改造。

## Acceptance Criteria
- [x] head 未变、仅评论/登记类整改的 qa 派发放行，并留痕整改来源。
- [x] 真实重复审查（普通「复审」语义、无整改声明）仍被拦截。
- [x] 拒绝响应含 `force` 字段名、示例与判重原因，并有单测覆盖。
- [x] 行为变更在 `docs/openapi/12-a2a.md` 说明。
- [x] 新增测试通过，相关既有 runtime/契约测试回归通过。