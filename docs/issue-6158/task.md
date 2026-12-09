# Task 拆解 — Issue #6158

- [x] T1 数据模型：`grape_t_task_commit_bindings` DDL + 注册迁移 202612080002 + 表归属。
- [x] T2 引擎：CAS 写入/读回/状态派生/从工作区解析写入 + `worktree_head_ref`。
- [x] T3 API：`/api/tasks/commit-binding` POST/GET，main.py 挂载，OpenAPI 清单登记。
- [x] T4 消费侧：tasks current 字段增补；runtime.public 跨域读口；repos workspace 按 task 过滤。
- [x] T5 接线：agent.py（worker）与 direct_executor.py（direct）建树成功后写绑定。
- [x] T6 测试：覆盖 CAS/读回/根因/工作区保护/真实工作区入口/task 过滤。
- [x] T8 QA 复审修复：CAS 原子化（条件 UPDATE + 微秒校验）、读失败区分
      （read_error 根因可达 / GET 503）、GET 透传 repo/issue/agent、唯一键冲突精确分类、
      迁移字面量登记；新增并发/读故障/上下文/merged_sha 分支校验/direct 真实入口测试。
- [x] T7 门禁：`make lint`、`scripts/check-arch.py`、AGENTS 指定回归测试。
- [ ] T9（延期，非本 PR）SRE 流程接入 `commit_on_ref`：合入记录取 merged_sha 并校验目标分支
      归属，归 SRE Agent/后续 Issue 承接（本 PR 仅交付原语 + 测试）。
- [ ] T10（延期，非本 PR）QA 应用侧流程接入：PR 源仓库/分支取完整 SHA、PR 正文陈旧且更新
      403 的处理、评论证据读回；归 QA Agent 后续 Issue 承接（本 PR 提供读回字段与校验原语）。
