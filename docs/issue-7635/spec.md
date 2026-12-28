# Spec: Issue #7635 — 归档内核 git_archive.py 用 raw git push 无凭据，done --stage sre 恒判 push_failed

> 来源：Issue #7635（后台反馈 47160）| 目标分支：weekly-mys
> 实现承载仓：`grape-dev/grape-skills`（内核生成副本）；本仓提供已验证落地补丁。

## Objective
- 让 `done --stage sre` 的归档推送复用平台统一凭据通道，标准 worker 运行时归档 push 可成功，不再恒定 `push_failed` 阻断交棒。
- 成功标准：无 git credential helper / 无 `BOT_*` token 的 worker 下归档 push 成功；缺凭据或鉴权失败时明细可定位，且不输出 token 值。

## Scope

### In Scope
- `_handoff_kernel/git_archive.py` 归档 push 分支（`run(["push", "origin", "HEAD"])`）在裸 push 失败后，先复用既有 `bootstrap_askpass_env()` 白名单 token 注入，再回落 `grape repos git credential` 一次性凭据。
- 一次性凭据只经 `GIT_ASKPASS` 子进程 env 传递；临时 askpass 目录在 `finally` 清理。
- 失败明细记录命中的环境变量名 / 失败类型，不记录 token 值。
- 四包同源副本（vod/issue/coding/sre）同步，并补 sre 回归测试。

### Out of Scope
- 不改平台凭据签发、仓库访问模型与 worker 运行时镜像。
- 不改归档目录结构、提交树 `ls-tree` 核验、base 快照三态。
- 不新增 token 存储方式，不把 token 写入产物。

## Acceptance Criteria
- [ ] 标准 worker 下归档 push 在裸 push 失败后经平台一次性凭据重试成功，不再恒定 `push_failed`
- [ ] token 值不出现在日志、detail、state 文件
- [ ] 凭据缺失/鉴权失败时 detail 可定位，临时 askpass 脚本被清理
- [ ] 不影响 no-repo bootstrap clone、归档 commit、回读远端 sha 与 ls-tree 核验
- [ ] 现有测试通过，并新增覆盖回落路径的测试

## 优先级
P1（阻断 sre 阶段归档交棒）