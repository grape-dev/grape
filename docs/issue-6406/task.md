# Task: Issue #6406 — qa_verdict_head_aligned 对齐锚点重写

- [ ] T1 `qa_verdict_dispatch_guard.py`：新增显式 head 锚点 / 诊断 sha 提取；
      pass 对齐判定改为锚点 ↔ 远端 head（fail 走原去重）；两条新 reason；断言日志。
- [ ] T2 `routes/webhook.py`：拒绝响应补充 `compared_head_sha` /
      `compared_live_head_sha` / `head_anchor` / `adopted_tip_sha` /
      `pushed_commit_sha` / `reanchor`；保留 #5270 可读 message/error。
- [ ] T3 `docs/openapi/12-a2a.md`：错误码表登记与自愈路径；契约 schema 补字段。
- [ ] T4 `tests/runtime/test_issue_6406_qa_verdict_head_anchor.py`：覆盖已对齐放行、
      仅 pushed_commit 不驱动判定、fail 同轮去重与 fresh context、错误码/自愈、断言日志、
      #5270 回归。
- [ ] T5 跑目标测试 + #5034/#5270 回归；自审查；推送并建 PR；通知 QA。