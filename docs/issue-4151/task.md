# Issue #4151 任务拆解

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 回归用例先行（双次 `finish()` 非空 + `_tmpdir` 复位 + `_workdir()` 外部删除重建） | `tests/insight/test_obs_llm_usage.py` | done（RED 已实证两条用例失败） |
| 2 | `_cleanup()` 复位 `self._tmpdir = None` | `src/domains/runtime/engine/usage_collect.py` | done |
| 3 | `_workdir()` 增加 `os.path.isdir` 校验并重建 | `src/domains/runtime/engine/usage_collect.py` | done（GREEN） |
| 4 | 回归 + 门禁（usage/insight/runtime 相关用例、`make lint`、`scripts/check-arch.py`） | — | done |
| 5 | 建 PR + Issue 评论 + A2A QA | — | done（PR #2175 已建、评论已发、已交办 QA） |
| 6 | 发布后 LogQL 验证 `usage_collect: copy/open sqlite failed` = 0 | 由 sre 执行 | out of scope |
| 7 | 合并最新 `origin/arch-weekly-11-ljt`，解 `lint.yml` 冲突（两侧新增 step 全保留：#4151 + #4347） | `.github/workflows/lint.yml` | done（合并后复跑：4151 回归 3 passed；`make lint` exit 0；`check-arch.py` PASS；基线失败集合与 `origin/arch-weekly-11-ljt` 逐条一致） |