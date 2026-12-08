# Issue #4992 方案设计：`_vcs_req` 单点 labels 写 403 二分

## 落点

`src/api/git_repo_api.py::_vcs_req`（上游 `UpstreamAPIError` 的 401/403 分支，`#4351` 已在该处附加
`error_code`）。labels 写信号取自 method + path + body，不改任何端点调用签名：

- `_is_labels_write(method, url, body)`：`POST .../labels`；`PATCH .../issues/{n}` 或
  `PATCH .../pulls/{n}` 且 `body["labels"]` 非空（翻译层 `apply_rules` 会丢弃空值，故「非空」即
  「本次确实在写 labels」）。PR 标签通道按平台二分：GitHub 走 `PATCH /issues/{n}`
  （`pr_labels_via_issues`），GitCode/Gitee/GitLab 直接进 `PATCH /pulls/{n}` body（复审 Optional 补齐）。
- `_labels_write_403_error_code(message)`：文案命中 apig/token 通道类 → `CREDENTIAL_TYPE_UNSUPPORTED`；
  命中权限拒绝类 → `REPO_WRITE_PERMISSION_REQUIRED`（并追加可行动提示）；否则回落
  `TOKEN_PERMISSION_INSUFFICIENT`。

## 为何不用新增函数参数

`_vcs_req` 被大量测试以 `fake_req(provider, method, url, token, payload=None)` 形式 monkeypatch；
新增关键字参数会破坏既有测试替身（TypeError），而 path+body 判据与 Spec v2「按 method+path 判定」
一致，且天然覆盖所有 provider（github/gitcode/gitee/gitlab 同形态 `.../labels` 与 `.../issues/{n}`）。

## 兼容性

- 非 labels 写 403、任一 401：`TOKEN_PERMISSION_INSUFFICIENT`（#4351 与
  `tests/api/test_issue_4351_comment_credential_receipt.py:90` 不回归）；
- `detail.code`（上游状态码）与 message 主体不变，仅在 `REPO_WRITE_PERMISSION_REQUIRED` 末尾追加提示；
- 404 的 #3397 大小写诊断分支不动。

## 测试

`tests/api/test_issue_4992_labels_write_403_reasons.py`：labels 写判据参数化（含 `PATCH /pulls/{n}`
PR 标签通道）、两类原因码（`create_label` / `update_issue` / `update_pull` 三入口）、未命中回落、
非 labels 403 回归、401 不参与二分、去掉 labels 后 body/assignee/milestone_id 成功回归、带 labels
成功路径 payload 对照。本套件与 `test_issue_4351_comment_credential_receipt.py` 已登记
`.github/workflows/lint.yml` 的 lint job（复审 Required CI 门禁）。

## 文档

- 仓内：`docs/openapi/10-git-repos.md` 的 `POST /labels` 与 `PATCH /issues/{number}` 补原因码表与口径；
- 跨仓：`grape-dev/grape-skills` 的 issue-cli 文档（跟踪单 `grape-dev/grape-skills#12182`），
  本仓 `skills/` 已被 `.gitignore` 忽略，不在此修改。