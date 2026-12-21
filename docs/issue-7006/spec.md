# Issue #7006 需求文档

## 目标
自动 requeue / 接管重派产生的任务起跑时必须持有可用的新任务级 `tk_`；无法在重派点
重签时，快照里不得留下已吊销的 token——执行侧要么在执行前同步补签成功（自愈），
要么不带废 token 起跑，首个平台调用失败即写出失败归因。任何 `runtime_blocked` 都能
从平台侧直接定位首个失败平台调用。

## 背景
`Takeover requeue terminate` 自动链路在吊销旧 worker 会话 token 后未重签，新执行沿用
已即时吊销的 `tk_`，首个平台调用 401 `SNAPSHOT_EXPIRED`，整轮执行报废；随后
`runtime_blocked` 的 `reason`/`detail` 为空，Issue 落 `awaiting_input` 不自动恢复。

## 范围（In Scope）
- 自动 requeue 的 terminate 段吊销旧 token 后，复用共享重签实现换发新 token 并回写
  `env_extra` 快照。
- 重签失败时清空快照里已吊销的 `GRAPE_SESSION_TOKEN`（与并发 token 写通道共用任务级
  锁、按原值 CAS 回写，绝不覆盖并发补签的新 token），并回报清空结果
  （`cleared`/`absent`/`kept`/`not_cleared`）与 `token_reissued=false`。
- 失败后执行侧语义（自愈 + 无废 token 起跑）：执行前 `sync_task_session_token`
  上下文完整则补签有效 token 继续执行（自愈）；上下文缺失或取锁持续失败则返回空串，
  任务不再携带废 token 起跑（无 token，CLI 回退到 `GRAPE_AUTH_FILE`/config），
  首个平台调用失败即由 `runtime_blocked` 归因，而不是带废 token 跑满整轮才 401。
- `runtime_blocked` 归因写入首个失败平台调用的 HTTP 状态、平台错误码
  （`SNAPSHOT_EXPIRED` / `TOKEN_REVOKED_OR_TASK_FINISHED` / `MISSING_TOKEN`）与 grape 子命令；
  错误码本身即判为凭据类，不要求同时出现 HTTP 401/unauthorized。

## 范围（Out of Scope）
- 人工重派路径行为重构（其已具备重签）。
- 环境契约 WARN 与任务级 DB 缺表 WARN。
- 凭据类失败受限自动恢复（N 次 + 留痕，需产品确认，不阻塞主线）。

## 验收标准
- 自动 requeue 后快照持有可用新 `tk_`；旧 token 立即失效。
- 重签失败时已吊销的 token 从快照清空，回报清空结果与 `token_reissued=false`；并发
  补签的有效 token 不被覆盖；下次执行前同步能补签则自愈，否则不带废 token 起跑并由
  首个平台调用的 `runtime_blocked` 归因。
- `runtime_blocked` 的 `reason`/`detail` 含实际出现的 HTTP 状态、平台错误码、CLI 子命令；
  仅凭平台错误码（无 401/unauthorized）也能归因，且不合成文本里没有的 HTTP 状态。
- 现有测试通过，新增测试覆盖重签成功 / 重签失败清空并回报 / 执行侧自愈 / 无 token
  起跑后首个平台调用归因 / runtime_blocked 归因（含 reason/detail 落库）。
