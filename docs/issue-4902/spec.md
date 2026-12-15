# Spec: Issue #4902 任务终态语义

## 目标

运行时任务真正完成、超时截断、无进展挂起、确定性权限阻断、被取消时，分别落可识别的
`finish_reason` 与 `stalled` 标记；`pipeline.status` 不得在未交付时静默呈现 `completed`。

## 终态模型

| 字段 | 取值 | 说明 |
|------|------|------|
| `finish_reason` | completed / timeout / stalled / blocked_permission / cancelled / failed / provider_empty_response | `failed` 为普通非零退出/未分类失败兜底；`provider_empty_response` 为 provider 返回空内容（no content / no tool calls）的可重试终态；其余为业务终态分类 |
| `terminal` | bool | completed/failed/cancelled/timeout_failed/success 为真 |
| `stalled` | bool | 无进展/静默挂起，或「completed 但未交付」可见标记 |

成功判据 = `finish_reason=completed` 且退出码为 0/缺省。`exit_code=0` 不再是唯一判据。

## 判定规则

1. 显式 `finish_reason`（失败归因落库）优先；
2. cancelled 优先于其它失败信号；
3. 确定性权限阻断（EACCES/EROFS/EPERM、Permission denied、只读文件系统、写入被拒）
   优先于超时/无进展 → `blocked_permission`；
4. `timeout_failed` / `phase=timeout` / 超时文本 → `timeout`；
5. `NO_PROGRESS`/`no_activity`/`repeated_step`/`phase=stalled` → `stalled`；
6. completed + 非零退出 → 不计成功；
7. 完成流曾静默（SELF_REPORTED_STREAM_LOST）保留 completed 但 `stalled=true`。

provider 空内容（Issue #6445）：引擎结构化 `error_kind=provider_empty_response` 即判定；
无结构化码时只采信「引擎自报 provider 错误标记 + 空内容指纹」的组合，任务自述的
result 文本不参与判定。该终态可重试——换 backend 或按 checkpoint 续跑，不整单判死。

## 双判据 Stall

`liveness.stall_verdict`：心跳缺失（`heartbeat_missing`）**或** 无进展（`no_progress`）
任一超窗即 stalled；两信号均缺失返回 unknown（不猜测）；已终态不判 stall。
生产接入：`scheduler._sweep_no_progress_tasks` 每轮读取最近进展
（`task_messages.created_at`）调用该判定；**仅远端（`EXEC_MODE_REMOTE`）任务**采信
`agent_runtimes.last_seen_at` 心跳，direct/远端失联降级路径按 unknown 处理（避免失联
runtime 的陈旧心跳误杀健康长任务）。窗口取 `liveness.heartbeat/progress_stall_window_seconds()`
（`LIVENESS_*_STALL_SECONDS` 生产生效），与既有活跃度/指纹判据并列驱动回炉/收口。

## 聚合 mismatch

`pipeline.status=completed` 且（需求仍停在途 `stage_not_advanced`，或存在 coding/sre
交付段但无 PR/分支/commit 证据 `no_delivery`）→ `mismatch=true` + `mismatch_reasons`，
并置 `stalled=true`。`stage_not_advanced` 不受停滞宽限抑制（completed 即暴露）；
交付证据必须含可定位值（PR 编号/链接、commit sha、分支名），裸词与无关 artifacts 不算。
人工闸门 `pending_review` / 取消 / 等待用户等暂停态抑制 mismatch。

## 兼容性

不新增数据库列；存量任务在读取时按既有信号（状态/exit_code/errors/result/failure_info）
推导终态语义。失败归因新增字段随 `failure_info` JSON 落库，旧读取路径忽略即可。
