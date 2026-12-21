# Issue #7006 方案设计

## 方案概述
把「强制轮换 + 失败清空」收敛为 `service.reissue_task_session_token` 单一实现：
`sync_task_session_token(force=True)` 成功后返回新 token；失败则清空任务快照中已吊销的
`GRAPE_SESSION_TOKEN` 并落诊断，回报清空结果（`{ok,token,snapshot,reason}`）。人工重派
（events）与自动 requeue（takeover
terminate 段）共用该实现，避免两条链路再次漂移。

## 实现路径
1. `src/domains/runtime/engine/service.py`
   - `reissue_task_session_token(task_id, clear_on_failure=True)`：调用既有
     `sync_task_session_token(force=True)`；失败清空快照并追加
     `SESSION_TOKEN_REISSUE_FAILED` 诊断。
   - `_clear_task_session_token_snapshot`：与 `sync_task_session_token` 共用任务级命名锁/库写锁，
     按原值 CAS 回写；只移除已失效 token，读到并发补签的有效 token 则保留，返回清空结果
     （`cleared`/`absent`/`kept`/`not_cleared`）。解密失败或读为空时拒绝回写，避免抹平环境快照。
2. `src/domains/runtime/engine/takeover.py`
   - `terminate_for_requeue` 在吊销旧 `tk_` 后调用共享重签，结果写入
     `out["token_reissued"]`/`out["token_snapshot"]` 并进入审计事件 payload。
   - `reissue_token` 参数默认开启；仅「终止后直接判死、不会起跑」的路径关闭。
3. `src/domains/runtime/routes/events.py`
   - `_reissue_task_session_token` 改为委托共享实现并返回重签结果；人工重派传
     `clear_on_failure=False`，语义不变（失败不改快照）；`_redispatch_success` 回执补
     `token_snapshot` 如实回报清空结果。
4. `src/domains/runtime/engine/scheduler.py`
   - 回炉 terminate 读取 `token_reissued`，失败时记录 `token_snapshot`，重签失败可见。
5. `src/domains/runtime/engine/stall_observe.py`
   - `classify_blocking_error` 平台 token 失效码本身即判凭据类，并从错误文本提取平台
     错误码与 grape 子命令，写入 `platform_error_code`/`cli_command`/`detail`。
   - `runtime_blocked` 留痕 payload 增加 `reason`/`detail`。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 重签实现归属 | service 单一共享函数 | 人工/自动共用，避免语义漂移 |
| 重签失败行为 | 自动 requeue：清空已吊销 token + 回报清空结果与 false | 移除废 token；执行前同步可补签则自愈，缺上下文则不带废 token 起跑，首个平台调用失败即归因 |
| 人工重派失败行为 | `clear_on_failure=False`，保持原有「强制轮换、失败不改快照」语义 | 人工重派不在本 Issue 范围，避免行为漂移 |
| 归因字段 | 结构化字段 + 可读 detail | 平台侧直接定位 HTTP 状态/错误码/子命令 |

## 风险与缓解
- 抽取共享函数影响人工重派：保持 force 轮换与返回值语义不变，回归既有测试。
- 清空 token 可能放大失败可见性：归因写全，便于快速定位与重派。