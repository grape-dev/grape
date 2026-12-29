# Issue #7527 需求文档：技能类反馈闭环与 issue_url 回填

## 目标
- 技能类反馈不得仅凭 `handler_remark` 直接置为 resolved，必须先新建或挂接真实 Issue 并回填 `issue_url` 与 `issue_number`。
- 批量汇总转单时，每条纳入批次的反馈同步写入同源的 `issue_url`/`issue_number`。
- 历史批量转单（如 46005/46013/46016 → #7515）可按审计映射回填 `issue_url` 或给出可审计口径。

## 范围
- `PUT /api/feedback/{fid}/status`：resolved 前校验技能类反馈的 Issue 关联；支持随请求挂接既有 Issue（`issue_number`/`issue_url`/`issue_repo_key`），同条 UPDATE 回填两列。
- `POST /api/feedback/link-issue`（admin）：批量挂接同一 Issue，逐个反馈回填同源 `issue_url`/`issue_number`。
- 转换器：新建/复用单时组内每条反馈同事务回写 `issue_url` 与 `issue_number`，二者来自同一 Issue 号。
- 历史回填脚本 `scripts/backfill_feedback_issue_url.py`：对无法自动推断目标仓的历史批量行显式给出 `issue_number -> repo_key` 或 `fid -> repo_key#issue_number` 映射，默认 dry-run、输出审计清单、可回滚。
- 回归测试覆盖新建单、挂既有单、批量转单三类路径及历史回填。

## 验收
- 技能类反馈无 Issue 关联（仅 remark）置 resolved → 拒绝，状态不变，返回 `ISSUE_LINK_REQUIRED`。
- 新建单/挂既有单/批量挂接后，`issue_url` 非空且尾号与 `issue_number` 一致。
- 历史批量单可按显式映射回填，dry-run 不写库、审计可查。
