# Spec: Issue #7074 — review-pass 对 processing 态落库缺失，review_point 恒为空

## 目标

让 `review-pass` 在 `processing` 态（含末节点归一与重复调用）写入可回读的 pass 快照，
使 `issues detail.review_point` 能读到非空 `status` 与轮次/head/evidence/时间/结果，
让依赖审核点状态做通过核验的流程无需手写 waiver 即可闭环。

## 范围

- `_review_pass_inner`：processing 直达、pending_review→processing、末节点归一三条路径
  均落 pass 快照；同 issue+轮次+head 重复调用返回 `already_persisted`，不重复落库。
- `_review_noop_reason` / 路由回执：保留既有 `reason` 值，新增三分语义码
  `noop_code=already_persisted|already_target|state_not_allowed`；`changed` 与真实落库一致。
- `review-pass` 入参新增显式 `evidence`/`waiver`/`round`/`head_sha`。
- `issues detail` / `issues status get` 的 `review_point` 投影回读 pass 快照；
  其余状态与无记录行维持原空投影形状。
- 新增 `issue.review_pass_record` 列承载结构化快照（result/status/round/head/evidence/waiver/at）。

## 非目标

- pending-review / finalize 既有路径重构。
- waiver 文件格式变更、历史空 `review_point` 批量回填。

## 验收

- processing 态 review-pass 后 `issues detail.review_point.status` 非空，含轮次/evidence/时间。
- 回执区分已落库 / 已是目标态 / 态不允许，且已落库时 `changed=true`。
- 显式 evidence/waiver 可登记；重复 issue+轮次+head 不产生第二条记录、不改终态。
- pending-review/finalize 回归通过。