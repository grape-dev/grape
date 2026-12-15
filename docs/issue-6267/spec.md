# Spec — Issue #6267（归并通知应标注目标整合单所属仓库全名）

> 权威 Spec 由 issue agent 发布在 Issue #6267 评论（id 207948434），此处仅存
> 摘要供离线检索；实现方案见同目录 `plan.md`，进度见 `task.md`。

## 目标

- A2A 归并（同技能 + 同根因，`verdict=merge`）通知的目标整合单引用改为
  全限定 `owner/repo#number`。
- 结构化候选 / `duplicate` 字段携带 `repo_key`，接收侧按 repo 限定查询，
  避免仅凭裸编号命中同名占位单。
- 边界不明确（`verdict=related`）的潜在关联单引用同样全限定。

## 关键验收

- 归并目标单 `ref` 含 `owner/repo#number`；结构化字段含 `repo_key` / `repo`。
- `run_a2a_dispatch` 归并（folded）响应透传全限定引用与 `repo_key`。
- 旧形态（无 `repo_key`）保持裸编号 `#N` / `PR #N` 兼容。
- 现有归并/去重测试通过，新增跨仓归并模板回归用例。