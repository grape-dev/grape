# Plan：Issue #7179 — a2a_event 派发幂等闸

## 决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 幂等键 | 仅 (repo, pr, head) / 加 agent+round | 加 agent+round | 同 head 可合法交办不同 agent；r5→r6 是合法新轮，不能被并发闸吞掉 |
| 无 head 键 | 拒绝 / 回落 seq | 回落 seq | issue 级无 head 锚点，同一事件重派仍需折叠；不同事件不互相吞 |
| 登记时机 | 派发层单独登记 / 与事件落库同锁 | 与落库同锁 | `append_guarded_a2a_event` 已持 db_lock，判重+登记+落库原子完成，消除空窗 |
| 重复出口 | 新建不可执行事件 / 直接返回已有 seq | 返回已有 seq + skipped | 不产生第二个可执行事件，调用方据 `already_dispatched` 判定勿重试 |
| 合法后续 | 无差别拦截 / 显式豁免 | force / 补发 / 幂等键重派 / 仅评论整改豁免 | 保持既有重派与复审语义 |
| 报告兜底 | 无 / 服务端推导 slot / marker 单槽 | marker 单槽 | 与正文可读性解耦，平台回帖与 agent 回帖共用同一协议 |

## 实现路径
1. `a2a_event_dispatch_dedupe`（新模块 + 迁移 202612210005）：键 `a2aev:`（pr+head+agent+round）
   或 `a2aseq:`（无 head）；台账 `UNIQUE(repo_key, dispatch_key)`，绑定事件 seq/状态；
   命中 failed/cancelled/superseded 或窗口过期允许抢占；同一事件首个派发放行、重入判重。
2. `append_guarded_a2a_event(dispatch_key=...)`：落库前原子占位，成功绑定 `registered`；
   重复返回 `duplicate_dispatch_key`（HTTP 200 幂等成功 + existing_seq）。
3. `webhook.a2a_endpoint`：派发键写入 payload `_a2a_dispatch_key` 并交给创建闸；
   force/补发/重派/仅评论整改不参与。
4. `event_pipeline`：a2a_event 落库后、入队前再判一次（覆盖非 guarded 入口与同事件重派）；
   seq 键回落；命中标 `event_skipped(duplicate_a2a_event_dispatch)` 并短路。
5. `report_slot_merge`（新模块 + 迁移 202612220002）：marker `<!-- grape-report:<key> -->`
   单槽；评论网关与系统回帖前抢占，已发布复用、并发等待超时 409 不写上游。
6. `prompt_builder`：qa 复审提示附 marker，供并发副本合并。

## 测试
- `tests/runtime/test_issue_7179_a2a_event_dispatch.py`：键/回落、判重与返回 seq、
  同事件首派/重入、可重试抢占、创建期登记、marker 单槽并发。
- 回归：#6880 / #6227 / #4909 / #4913 / #1770 / #544 / #4088 / #5132。