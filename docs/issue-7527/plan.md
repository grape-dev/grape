# Issue #7527 方案设计：反馈闭环缺陷修复

## 根因
1. `PUT /api/feedback/{fid}/status` 只检查关联 Issue 是否终态，不要求技能类反馈先有 Issue 关联；无单号/无链接时仅凭 `handler_remark` 即可 resolved。
2. 状态更新接口不接受 Issue 关联字段，批量汇总转单只能单写 `issue_number`，`issue_url` 留空。
3. `user_feedback.repo_key` 是反馈来源仓，批量单落在目标仓（如 `grape-dev/grape`）时无法从行本身推断目标仓，历史批量行需显式映射回填。

## 实现
- `src/domains/mgmt/routes/feedback.py`
  - 新增链接解析统一口径：`issue_url` 尾号与 `issue_number` 必须一致；只给 `issue_number` 时按目标仓（`issue_repo_key` 优先，缺省行 `repo_key`）派生链接；官方支路不拿任务 Issue 号冒充修复单。
  - 技能类识别：`skill_id`/`skill_name` 非空或 `handler_remark` 含「技能自身问题」。
  - 置 resolved 前校验有效 `issue_url`；缺失返回 `success=false, code=ISSUE_LINK_REQUIRED`，不落库。
  - 状态更新同条 UPDATE 写入 `issue_url`/`issue_number`；新增 admin 批量挂接端点 `POST /api/feedback/link-issue`。
  - 只读回填沿用 `_backfill_issue_urls`。
- `src/domains/mgmt/public/__init__.py`：新增批量回填/挂接用具名 SQL（任意拓扑）。
- `src/api/feedback_issue_converter.py`：组内回写保证 `issue_url` 与 `issue_number` 同源（同一 Issue 对象）。
- `src/domains/mgmt/feedback_issue_backfill.py` + `scripts/backfill_feedback_issue_url.py`：历史批量单显式映射回填（dry-run/apply/rollback）。
- 历史口径：46005/46013/46016 → `gitcode:grape-dev/grape#7515` 等批量行使用 `--issue-repo 7515=gitcode:grape-dev/grape --apply` 回填；未提供映射的行不猜测目标仓，输出待人工确认清单。
