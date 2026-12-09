# Issue #5129 方案设计

## 实现分层
1. **入口锚点校验（webhook.a2a_endpoint）**
   - 缺 `issue_number` 时接受 `pr_number`，要求为正整数；
   - 两者都缺失 → `400 A2A_MISSING_ANCHOR`，`detail` 含 `missing_fields` / `hint` / `example`。
2. **事件锚点维度**
   - 真实 Issue：`_event_anchor=<issue_number>`，行为不变；
   - PR：`_event_anchor=pr_<n>`，事件 `issue_id=#pr_<n>`、`entity_type=pull_request`，
     `payload.issue_number` 保持空串，不伪造 Issue 号。
3. **防回声复用**
   - PR 锚点在建事件前走 `_has_active_a2a_event`；
   - 落库统一走 `append_guarded_a2a_event`（窗口/活跃/指纹复查原子化），新增可选 `entity_type`。
4. **派发与上下文**
   - `evt.issue_id` 使用统一锚点，`run_a2a_dispatch` 的终态重放/入队均按 `#pr_<n>`；
   - `payload.pr_number` 驱动下游 `PR_NUMBER` 注入；`#pr_` 伪 id 不注入 `ISSUE_NUMBER`。

## 风险
- 下游对 `issue_number` 的隐式依赖：保留 issue 路径零改动，PR 路径仅使用伪 id 锚点。
- 防回声：PR 路径复用同一活跃事件查询与原子落库门禁。
