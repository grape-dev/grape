# Issue #6147 Spec — queue_starved 遇 UUID user_id 抛 ValueError

## Objective

修复 #4443 防饿死机制在任务 `user_id` 为 UUID 形态（D105 后 `grape_accounts.id` 为 UUID
字符串，session/自动派发类任务）时被整体静默跳过的问题：

- 入队空候选闸门（`probe_claim_candidates`）对 UUID 任务失效；
- `_scope_covers(scope='user')` 无法完成匹配；
- 单条 UUID `user_id` 的 queued 行中断整轮龄期扫描。

## Scope

In scope（`src/domains/runtime/engine/queue_starve.py`）：

- `probe_claim_candidates()`：covering / broadcast_off 两处 `int(user_id or 0)`。
- `_scope_covers()`：`int(_uid) == int(user_id)`。
- `sweep_queue_starved_once()`：循环内 `user_id=int(uid or 0)` 及整轮异常收口。

Out of scope：任务入队/分配业务语义、DB schema 迁移、认领侧 `_engine_scope_ok`。

## Technical Approach

1. 新增 `_safe_uid(value) -> (int, str)`：非数字（UUID）→ `(0, 原串)`，纯数字 →
   `(数值, 原串)`，绝不抛异常。
2. `_scope_covers(scope='user')` 先按原始串相等匹配（UUID 唯一可走路径），再按安全整型
   后的数值比较（int / 数字串混用）。
3. `_uid_of()` 用 `norm_uid` 归一账号 id，避免对 UUID 裸 `int()`。
4. sweeper 循环体逐任务独立 `try/except`：异常仅跳过该行并记结构化诊断
   （`task=/repo_key=/pool_tag=/error_type=/error=`），保证其余任务继续扫描。
5. 入队闸门被跳过时输出同结构化的 `key=value` 诊断日志，替代裸 WARNING。

## Acceptance Criteria

- [x] UUID `user_id` 任务入队：gate 不抛 `ValueError`，global 引擎存在时判为有覆盖。
- [x] 库中存在 UUID `user_id` queued 行时，`sweep_queue_starved_once()` 对其余任务正常
      给出 `queue_wait_warn` / 超时 cancelled，不整轮 abort。
- [x] 回归用例覆盖 UUID 与整型两类 user_id，且 `_scope_covers(scope='user')` 字符串匹配
      路径有断言。
- [x] 日志面不再出现 `queue-starved gate skipped ... invalid literal for int()`。
- [x] 既有 queue_starve 测试全部通过。