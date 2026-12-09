# Issue #6147 Plan

## 改动点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/queue_starve.py` | 新增 `_safe_uid`；`_scope_covers` 字符串+数值双路径；`_uid_of` 用 `norm_uid`；`probe_claim_candidates` 接收原始 user_id；sweeper 逐任务 try/except |
| `src/domains/runtime/engine/service.py` | 入队闸门跳过日志改结构化 `key=value` |
| `tests/runtime/test_issue_6147_uuid_user_id.py` | UUID / 整型 user_id 回归 + 逐任务隔离用例 |

## 关键决策

- 非法 uid：回 0 + 保留原串（数值路径不崩，`scope=user` 字符串匹配不丢身份）。
- 扫描隔离粒度：逐任务，单行脏数据不中断全站巡检。
- 语义边界：仅修正 uid 解析与异常隔离，不改认领/分配判定。

## 测试

`python3 -m pytest tests/runtime/test_issue_6147_uuid_user_id.py \
  tests/runtime/test_issue_4443_queue_starved.py \
  tests/runtime/test_issue_5935_broadcast_judgement.py -q`