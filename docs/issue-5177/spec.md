# Issue #5177 · 基线门禁口径：棘轮漂移自检 + tests/runtime 已知失败清单

## 目标

让「基线本来就红」与「本任务引入的失败」在门禁层可机读地区分：基线计数与实测脱节时门禁
直说「需刷新基线」并给出实测值；`tests/runtime` 的既有失败进可机读清单，新增失败与已修复项
分别判红。

## 范围

- `scripts/ratchet_common.py`：漂移判定、漂移报错文案、「只许收紧」的基线更新守卫（各棘轮共用，名单式基线按新增条目判）。
- `scripts/check_async_blocking.py`、`scripts/check_undefined_names.py`、`scripts/check_f811.py`：
  基线计数 ≠ 实测即失败（上升与下降两向），`--allow-increase` 显式确认抬升。
- `scripts/run_runtime_tests.py` + `configs/runtime_quarantine_baseline.json`：`tests/runtime`
  失败分类（已知 / 新增 / 滞留）。
- `Makefile` 的 `test-runtime-baseline`、`.github/workflows/lint.yml` 的独立 job、`tests/README.md` 维护说明。

## 不在范围

- 修 `src/domains/runtime/issue_resume.py:26` 等既有 async 阻塞形态（属运行态改造，另行处理）。
- `make lint` 是否执行 `tests/runtime`：保持只跑静态门禁。

## 验收

- [ ] 权威基线（`dev-liufei`）上 `make lint` 退出码 0
- [ ] 各棘轮在基线计数 ≠ 实测时输出「需刷新基线」+ 实测值并退出 1（上升、下降两向）
- [ ] `configs/runtime_quarantine_baseline.json` 可机读；新增失败与清单内失败可区分
- [ ] 未带 `--allow-increase` 时拒绝抬升任何棘轮 / 清单
- [ ] undefined-names 保持 0 基线
