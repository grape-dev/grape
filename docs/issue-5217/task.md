# Task: Issue #5217

| # | 任务 | 状态 |
|---|------|------|
| 1 | 触发路径：`begin_stage_round` 置 running、`fill_round+1`、隔离上一轮 hash | ✅ |
| 2 | 落盘路径：`finish_stage_round` 组装终态 + 新 hash + updated_at | ✅ |
| 3 | 原子持久化：`atomic_write_json`（tmp + `os.replace`）+ `read_json` 降级 | ✅ |
| 4 | 读取路径：`expose_stage_meta` 同轮一致，内部 `prev_*` 不下发、`fill_round` 增量 | ✅ |
| 5 | 文件级状态机：`StageMetaFile` begin/finish/view（锁内读-改-原子写） | ✅ |
| 6 | 向后兼容：旧 `status`/`output_hash` 调用方语义不变，无 status 历史行不误清空 | ✅ |
| 7 | 测试：状态迁移、多次重判单调、无「终态+旧hash」、原子读写、并发 begin | ✅ |
| 8 | 接入契约：vod 触发/落盘/读取三处改动清单 | ✅ |
| 9 | 门禁：新增测试 + 运行时回归套件 + `make lint` + `scripts/check-arch.py` | ✅ |