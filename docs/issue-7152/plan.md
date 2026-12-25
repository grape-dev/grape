# Plan: Issue #7152

## 落点核验（阻断本仓实现的硬事实）
需求描述的 `scripts/_handoff_kernel/git_archive.py` 不在 grape-dev/grape：

- 本仓 `weekly-mys` 工作树无 `scripts/_handoff_kernel`，全仓 grep
  `git_archive` / `BOOTSTRAP_BARE_CANDIDATES` / `ASKPASS_TOKEN_ENVS` 无实现命中。
- 官方技能由独立仓库 grape-dev/grape-skills 供给，`scripts/sync_skills.sh` 在构建/部署时
  拉取并铺入 `.grape/skills/<agent>/`；`.gitignore` 明确忽略 `skills/vod|issue|coding|qa|sre|chat`。
- 内核实文件在 grape-dev/grape-skills：
  - `skills/vod/feedback-loop/article-vod/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/sre/app-release/article-sre/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/coding/content-generation/article-coding/grape/scripts/_handoff_kernel/git_archive.py`
  - `skills/issue/feedback-loop/article-issue/grape/scripts/_handoff_kernel/git_archive.py`
  - （qa `article-qa` 在 main 已无该内核副本，四包一致。）

平台授权：本任务会话仅授权 grape-dev/grape 的 git 凭据；`grape repos git credential
--owner grape-dev --repo grape-skills` 返回 403「仓库不在授权范围（会话任务需将
gitcode:grape-dev/grape-skills 声明为实现仓库或加入场景关联仓库）」。因此本任务无法
向真实承载仓推送。

## 结论
内核三项改造必须由 **grape-dev/grape-skills** 的 coding 任务承接（声明该仓为实现仓库）。
本 PR 提供已验证的落地补丁与验证证据，供该仓直接套用；不在本仓凭空新建同名内核
（派发约定禁止）。

## 根因
1. **no_repo**：`BOOTSTRAP_BARE_CANDIDATES` 仅探测 `./.grape-repo.git` 与
   `./.grape/bare-cache`，未包含平台 bare 镜像 `{WORKSPACE}/{owner}/{repo}/codebase`
   在 article workdir 下的相对位置 `../../codebase`。
2. **push_failed**：`ASKPASS_TOKEN_ENVS` 只读 `BOT_*`/`USER_*` 环境变量；平台已停止向
   agent 进程注入 VCS token（`executor.py` P2：不改写 env）。标准 worker 无这些变量，
   裸 `git push` 无凭据通道，必然失败。
3. **duplicate 误判**：`duplicate_handoff_exists` 把任意历史 `a2a_event` 当重复；重派/
   重跑时，已 `completed` 的同棒会把新交办挡掉。

## 补丁要点（`patches/article-handoff-issue-7152.diff`）
四包内核与 handoff 同源同改：

| 文件 | 改动 |
|------|------|
| `_handoff_kernel/git_archive.py` | bare 候选补 `../../codebase`，候选需 `rev-parse --is-bare-repository` 自证；抽 `_askpass_env()`；新增 `platform_credential_env()` 经 `grape repos git credential` 换一次性凭据（owner/repo 取 `REPO_OWNER`/`REPO_NAME`）；clone/push 失败各回落一次该通道，临时目录 `finally` 删除 |
| `grape_handoff.py` | duplicate 命中排除 `status=completed` 段；coding/issue 由裸子串匹配升级为解析 `segments[]` 后过滤，解析失败才回退子串 |
| `scripts/selftest_handoff_body.py`（vod） | 新增：push 失败回落凭据且凭据仅入子进程 env、临时目录即删；bare 候选含 `../../codebase`；completed 段不算重复 / in-flight 仍算 |

安全约束：一次性凭据只进 `GIT_ASKPASS` 子进程 env（`GRAPE_GIT_PASS`），不写文件、
不进返回值/日志/失败明细；失败明细只记非敏感原因。

## 验证
见 `patches/verification.txt`：vod 自检 24/24，sre 包 pytest 83 passed，全部改动
`py_compile` 通过。

## 交付步骤（grape-skills 侧）
1. 以 main 为 base 建 `feat/issue-7152`，套用本 diff。
2. 跑 `python3 skills/vod/feedback-loop/article-vod/scripts/selftest_handoff_body.py`
   与 `python3 -m pytest skills/sre/app-release/article-sre/tests -q`。
3. 建 PR（base main），在 Issue #7152 回帖并 A2A QA。