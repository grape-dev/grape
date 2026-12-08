# Plan: Issue #5440 — SHA-256 对象格式适配

## 技术路线
适配路线为主 + 纳管前置拦截兜底：能适配则直接纳管 SHA-256 仓；仅当运行环境确实不支持时
（SHA-256 远端 + git<2.29）前置拦截并给出迁移指引。

## 实现
1. **格式检出（repogit.py）**
   - `git ls-remote --heads <url>` 输出 oid 长度判定：40→`sha1`，64→`sha256`；
     空仓/网络/鉴权失败返回空串（未知），回落 SHA-1。
   - `repo_object_format(base)` 用 `git rev-parse --show-object-format` 读取本地 bare 仓格式。
   - `object_format_supported(fmt)` 以 git>=2.29 作为 SHA-256 支持门槛。
   - `object_format_from_mismatch_stderr()` 从 fetch `mismatched algorithms` 报错萃取 server 格式。
2. **建仓/自愈（repogit.py `ensure_repo_base`）**
   - 新建：`git init --bare [--object-format=sha256] <base>`。
   - 已有 base 与远端格式不一致：复用 corrupt 清理路径删除重建，事件日志记
     `object_format_mismatch`。
   - fetch 报 `mismatched algorithms` 且此前格式未知：按报错推断 server 格式，清理重建后重试一次。
   - 环境不支持 SHA-256：稳定错误码 `GIT_OBJECT_FORMAT_UNSUPPORTED`，fail-closed。
3. **纳管前置校验（onboarding.py）**
   - `preflight_object_format(repo_key, token)`：远端 SHA-256 且 git<2.29 → `ok=False` +
     `SHA256_OBJECT_FORMAT_UNSUPPORTED` + 迁移指引；未知格式/SHA-1 放行。
   - `_create_onboarding_tasks` / `retry_onboarding_task` 入口前置调用，拦截时不再创建注定失败的
     引导任务。
4. **SHA 识别放宽（全链路 40 位假设点）**
   - `a2a_sha_authority._SHA_RE` 由 `{7,40}` 放宽为 `{7,64}`，保留「至少含一个 a-f」与前后边界断言。
   - 其余 40 位硬编码点同步放宽并保留完整/短 SHA 语义：`node_artifacts`（commit 关键字 7~64，
     完整 sha 40/64）、`qa_verdict_dispatch_guard`（head 文本 7~64）、`runs._shape_commits`（7~64）、
     `issues_center._is_full_sha`（完整 40 或 64 位）。
5. **纳管拦截结果回传**
   - `_create_onboarding_tasks` / `trigger_onboarding` 返回结构化结果；`create_from_template`
     把 SHA-256 拦截的 message+migration 并入 `host_warning` 与响应 `onboarding` 字段，API/UI 可见。
6. **热路径与失败码**
   - 已有健康 base、格式可读且 origin URL 未变时跳过网络 `ls-remote`；远端切换格式由 fetch
     `mismatched algorithms` 兜底。
   - fetch 兜底重建时 init/remote_add 失败直接返回，避免 `_fail("fetch")` 覆盖
     `GIT_OBJECT_FORMAT_UNSUPPORTED`。
7. **project_info/builder.py**
   - 核验无 40 位硬编码，对象寻址由 git 实际格式决定（无需改动）。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 落地路线 | 适配为主 + 环境不满足时拦截 | 重建仓损失仓库身份，不能作为唯一出路 |
| 格式检出 | ls-remote oid 长度首选，fetch 报错兜底 | 主动可靠、无额外协议解析；空仓由 fetch 兜底 |
| 已有 base 不匹配 | 清理重建 | 复用 corrupt 自愈路径，幂等 |