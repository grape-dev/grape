# Plan: Issue #5217 — run stage meta 同轮一致状态机

## 方案
把「重判触发 / 产物落盘 / 读取组装」三条路径收敛到单一模块
`src/domains/runtime/engine/run_stage_meta.py`，用 `fill_round` + 原子写保证同轮一致，
避免各节点各写一份 meta 改写口径导致 status 与 output_hash/updated_at 跨轮混搭。

与 Issue #4926 一致：写侧/读侧的实际改动点在 vod 任务编排运行时（`/opt/vod/data/runs`、
`step/classify/run`、`/api/vod/runs/{id}`），本仓只提供共享组件 + 接入契约 + 回归。

## 改动清单
| 文件 | 类型 | 说明 |
|------|------|------|
| `src/domains/runtime/engine/run_stage_meta.py` | 新增 | `begin_stage_round` / `finish_stage_round` / `expose_stage_meta` / `StageMetaFile` / `atomic_write_json` / `read_json` |
| `tests/runtime/test_issue_5217_run_stage_meta.py` | 新增 | 状态迁移、多次重判单调、无终态+旧hash、向后兼容、原子读写、并发 begin |
| `docs/issue-5217/{spec,plan,task}.md` | 新增 | 需求/方案/任务存档 |
| `docs/issue-5217/integration.md` | 新增 | vod 侧触发/落盘/读取三处接入契约与改动清单 |

## 关键决策
1. **触发即重置**：`begin_stage_round` 在产物落盘前就把 `status/state` 置 running，首拍即见；
   仅靠落盘时翻新无法阻止第一拍误判。
2. **旧产物隔离**：上一轮 `output_hash` / `updated_at` 移入内部 `prev_output_hash` /
   `prev_updated_at`，`expose_stage_meta` 不下发，非终态轮本轮 `output_hash` 为空。
3. **轮次判据**：`fill_round` 每次触发 +1，读取时缺省 0，纯增量字段对旧调用方向后兼容。
   调用方可把 `fill_round` 变化 + `updated_at` 变化作为终态判据，避免只看 `status`。
4. **原子落盘**：同目录 tmp + `os.replace`，`finish_stage_round` 一次性写终态 + 新 hash +
   updated_at，读侧不会看到「终态 + 旧 hash」中间态。
5. **并发安全**：`StageMetaFile` 的 begin/finish 在进程内线程锁 + best-effort `fcntl`
   文件锁内做「读-改-原子写」，并发重判不丢 `fill_round` 增量。
6. **异常边界**：`read_json` 对缺失/损坏/非对象降级为空快照并告警，不抛主链路；
   `finish_stage_round` 对非终态显式 `ValueError`，防止 running 被误写成终态。

## 验证
```bash
python3 -m pytest tests/runtime/test_issue_5217_run_stage_meta.py -q
python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py \
  tests/runtime/test_issue_2245_git_writable.py -q
make lint
python3 scripts/check-arch.py
```