# Spec: Issue #7152 — article-vod 归档内核在无 BOT_GITCODE_TOKEN 运行时必然 no_repo/push_failed

> 来源：Issue #7152（后台反馈 43138）| 目标分支：weekly-mys
> 本文件固化需求与范围；实现承载仓见 `plan.md`。

## Objective
- 修复 article 流水线归档内核，使其在标准 worker 运行时（未注入 `BOT_GITCODE_TOKEN`
  等白名单凭据变量）也能稳定完成 bare 仓库定位与结果推送。
- 成功标准：标准 worker 下 article-vod 归档不再出现 `no_repo` / `push_failed`，
  无需手工软链 codebase 或手工注入 `GIT_ASKPASS`，派生凭据不落盘、不打日志。

## Scope

### In Scope
- bootstrap bare 候选路径纳入平台同级 `codebase` 缓存（`../../codebase`）。
- 克隆 / push 失败时回落 `grape repos git credential` 派生一次性凭据，仅经
  env / `GIT_ASKPASS` 传给 git 子进程，用完即删。
- duplicate 检查排除 `completed` 段，避免已完成段被误判为重复而阻断交办。
- 覆盖上述分支的自检用例。

### Out of Scope
- #7143（`ls-tree --name-only` 非 ASCII 路径 quotePath 判定）。
- #7154（相对目录口径不一致）。
- 变更平台凭据签发策略、新增凭据接口。
- 改变 worker 运行时镜像/环境预置。

## Acceptance Criteria
- [ ] 未设置 `BOT_GITCODE_TOKEN` 的标准 worker 下，article-vod 归档不再出现 `no_repo`。
- [ ] 私有远端归档无需手工软链/注入即可 push 成功，不出现 `push_failed`。
- [ ] 派生的一次性凭据不出现在任何文件、日志、评论中。
- [ ] duplicate 检查不再误判 `completed` 段。
- [ ] 现有测试通过，新增用例覆盖新分支。