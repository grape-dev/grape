# Plan: Issue #6406 — qa_verdict_head_aligned 对齐锚点重写与显式重锚

## 方案

在既有 #5034/#5270 门禁（`src/domains/runtime/engine/qa_verdict_dispatch_guard.py`）
内把 verdict=pass 的对齐判定锚点改为「调用方显式 worktree / 交付 head ↔ 远端
`pulls.get(head).sha`」，transfer 字段（adopted tip / pushed commit）仅作诊断；
扩展 `/api/a2a` 拒绝响应与错误码登记。不改 QA 判定与 force 语义。

### 组件

| 组件 | 文件 | 职责 |
|---|---|---|
| `dispatch_head_anchor` | `qa_verdict_dispatch_guard.py` | 从派发 payload 提取显式 head 锚点与来源 |
| `diagnostic_transfer_shas` | 同上 | 提取 adopted tip / pushed commit 仅作诊断 |
| `evaluate_coding_dispatch` | 同上 | pass：锚点与远端 head 比对放行/fail-open；fail：走同轮去重与 fresh context |
| `_a2a_qa_verdict_skip_response` | `routes/webhook.py` | 返回两枚比对 sha、锚点来源、诊断与 reanchor 自愈路径 |
| 错误码表 / 契约 | `docs/openapi/12-a2a.md`、`contracts/a2a_handoff*.schema.json` | 登记 `qa_verdict_head_aligned` + 新字段 |

### 判定顺序（新增部分）

1. 读取最新 QA verdict 并解析远端 PR head。
2. 若 payload 显式给出 head 锚点且 verdict=pass：
   - 锚点 == 远端 head → `allow`，`reason=head_anchor_aligned_reanchor`；
   - 锚点 != 远端 head → `allow`（fail-open），`reason=head_anchor_mismatch_fail_open`，
     输出断言日志（两枚 sha + adopted/pushed 诊断）；两种情况都不返回
     `qa_verdict_head_aligned`。
3. verdict=fail → 显式锚点不越过同轮去重：仍按 verdict head 对齐执行
   `find_coding_dispatch_for_qa_verdict` 去重与 `build_fresh_coding_context`。
4. 无显式锚点 → 维持既有 verdict 对齐判定；pass + aligned + 非工序 → `block`，
   并输出「已对齐仍拒绝」断言日志。

### 自愈路径

拒绝响应 `reanchor` 字段：在 `payload` 传 `head_sha`（worktree HEAD / 已确认交付
head），守卫据此与远端 head 对齐后放行；锚点无法证明一致时 fail-open 并留断言日志。

## 测试

`tests/runtime/test_issue_6406_qa_verdict_head_anchor.py`：

- 显式 `head_sha == live head` → 放行（不返回 `qa_verdict_head_aligned`）；
- 仅 `pushed_commit` / `adopted tip` 传入（无显式 head 锚点）→ 不驱动判定；
- 显式锚点与 live head 不一致 → fail-open 放行 + 断言日志；
- verdict=fail + 对齐显式锚点 → 同轮去重、最新 Required 清单注入不被跳过；
- 拒绝响应含 `compared_head_sha` / `compared_live_head_sha` / `reanchor`；
- #5270 可读 message/error 回归保持。