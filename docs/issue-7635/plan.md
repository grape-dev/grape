# Plan: Issue #7635

## 落点核验（阻断本仓直接实现的硬事实）
归档内核不在 `grape-dev/grape`：

- 本仓工作树无 `skills/sre/.../_handoff_kernel/git_archive.py`，全仓 grep `git_archive` / `platform_credential_env` 无实现命中。
- 官方技能由 `grape-dev/grape-skills` 供给，构建时 `scripts/sync_skills.sh` 拉取并铺入 `.grape/skills/<agent>/`。
- 内核实文件在 grape-skills 四包：
  - `skills/vod/feedback-loop/article-vod/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/sre/app-release/article-sre/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/coding/content-generation/article-coding/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/issue/feedback-loop/article-issue/grape/scripts/_handoff_kernel/git_archive.py`

平台授权边界：本任务会话仅授权 `gitcode:grape-dev/grape` 的 git 凭据。
`grape repos git credential --owner grape-dev --repo grape-skills` 返回 403
「仓库不在授权范围（会话任务需将 gitcode:grape-dev/grape-skills 声明为实现仓库或加入场景关联仓库）」。
因此本任务无法向真实承载仓推送分支/建 PR。

## 结论
内核改造由**声明 `grape-dev/grape-skills` 为实现仓库**的 coding 任务承接；本 PR 提供已验证的落地补丁与证据，供该仓直接套用。
不在本仓凭空新建同名内核（派发约定禁止）。

## 根因
`git_archive()` 归档 push 走裸 `git push origin HEAD`，依赖进程环境的 credential helper / `GIT_ASKPASS`。标准 worker 未注入 `BOT_*` token，也没有 credential helper，裸 push 必然报
`could not read Username for 'https://gitcode.com'`，`pushed=False` → `reason=push_failed`。
同文件已有 `bootstrap_askpass_env()`，但只用于 no-repo clone，未用于 push；平台 `grape repos git credential` 可用但未被调用。

## 补丁要点（`patches/article-handoff-issue-7635.diff`）
四包 `_handoff_kernel/git_archive.py` 同源同改（sha1 一致）：

| 改动 | 说明 |
|------|------|
| 抽 `_askpass_env(token, username="")` | 把一次性 token 包成临时 `GIT_ASKPASS` 脚本 + 子进程 env；token 只进 env；`username` 为空时不覆盖进程已有的 `GRAPE_GIT_USER`（白名单通道既有行为不变） |
| `bootstrap_askpass_env()` 复用 `_askpass_env` | 白名单 token 注入行为不变；两个凭据通道统一返回 `((临时目录, env), 说明)` |
| 新增 `_origin_owner_repo()` / `platform_credential_env(cwd, git)` | `grape repos git credential` 的 owner/repo 优先从 `git remote get-url origin` 派生（与 push 目标同源），取不到才回落 `REPO_OWNER`/`REPO_NAME`；失败返回非敏感原因 |
| push 分支回落链 | 裸 push（origin HEAD / push）失败 → 白名单 `GIT_ASKPASS` 重试 → 平台一次性凭据重试；`_push_with_cred()` 统一 `finally` 删临时目录 |
| push_detail 诊断 | `out[:400-len(cred_note)] + cred_note` 为回落说明预留长度，长失败输出不截掉诊断；只记环境变量名与失败类型，不记 token |
| 换券输出解析 | 仅接受 JSON 对象且 `data` 为对象，非对象 JSON 只回落为可定位原因，不抛 `AttributeError` |

回退路径（硬约束 11）：白名单无 token、origin 与环境变量都取不到仓库、平台凭据 403/超时/非 JSON/非对象/无 password 都只产生 `(None, 原因)`，push 仍按 `push_failed` 返回，不改变既有判据；`_push_with_cred()` 保证无论成功失败都清理临时目录。

安全约束：一次性凭据只经 `GIT_ASKPASS` 子进程 env 传递，不写文件、不进返回值/日志/失败明细。

## 验证
见 `patches/verification.txt`：sre selftest 34/34 passed（含回落、origin 派生、非对象 JSON、诊断截断用例），vod selftest 18/18，四包 `py_compile` 通过，补丁 `git apply --check` 通过（base main 6d89548a）。

## 交付步骤（grape-skills 侧）
1. 以 `main` 为 base 建 `feat/issue-7635`，套用本 diff。
2. 若共享库真源（生成头声明的 `_shared/article-handoff/lib/git_archive.py`）在仓内可达，先同源改真源再跑 `scripts/sync-handoff.py` 再生，避免 `verify.verify_all` 判副本不一致。
3. 跑 `python3 -m pytest skills/sre/app-release/article-sre/tests -q` 与
   `python3 skills/vod/feedback-loop/article-vod/scripts/selftest_handoff_body.py`。
4. 建 PR（base main），在 Issue #7635 回帖并 A2A QA。