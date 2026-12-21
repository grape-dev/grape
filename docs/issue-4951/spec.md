# Spec: Issue #4951 — PR 正文无关 #N 的越界关联与误关

## 目标

`grape git-repo pulls create` 显式传 `related_issue_nums` 时，平台从 PR 正文扫描出的
额外 `#N` 必须让调用方可见；`auto_close_issues=true` 的关闭集合只采纳显式关联与正文
声明式引用，正文顺带提及的编号不进入关闭链路。

## 范围

- `create_pull`：对上游回传 `e2e_issues` 与请求范围做差集，越界条目写入响应
  `unexpected_related_issues`（仅告警，不静默剔除已落库关联）。
- 关闭集合：显式 `related_issue_nums` 优先；未显式传参时仅取正文声明式引用
  （`Closes/Fixes/关联/修复/关闭 #N`），排除背景提及。
- GitHub provider 追加 `Closes #N` 时使用同一关闭集合，避免正文提及被升级为关闭。
- `help/api/10-git-repos.md` 补充正文 `#N` 自动关联提示。

## 非目标

- 不改 GitCode 上游接口行为，不改 Issue #728 的正文剥离语义（代码块/行内代码/引用块）。
- 不对已产生的越界关联做自动 unlink。

## 验收

- 显式 `[X]` + 正文 `#Y`：响应出现 `unexpected_related_issues=[Y]`。
- 同场景 `auto_close_issues=true`：仅 `X` 进入待关闭集合，`Y` 不关闭。
- 无显式关联时正文声明式 `Closes #N` 仍按原语义关闭，背景提及不关闭。
- 现有测试通过，新增用例覆盖告警与关闭白名单。