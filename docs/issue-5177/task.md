# Issue #5177 · 任务拆解

| # | 切片 | 落点 | 判定 |
|---|------|------|------|
| 1 | 漂移判定与更新守卫 | `scripts/ratchet_common.py`、`tests/scripts/test_ratchet_common.py` | 漂移上升与下降判定 + 拒绝抬升用例绿 |
| 2 | async-blocking 接入 | `scripts/check_async_blocking.py`、`configs/async_blocking_baseline.json` | 上升/下降均报「需刷新基线」并 exit 1；基线 282 → 283（`--allow-increase`） |
| 3 | undefined-names 接入 | `scripts/check_undefined_names.py` | 0 基线保持；基线损坏不回落成 0 静默放行；`--update` 只收紧 |
| 4 | f811 接入 | `scripts/check_f811.py`、`configs/f811_baseline.json`、`pyproject.toml` | 上升列新增项、下降报需收紧；退出码 0/1/2 契约不变；基线 72 → 66 |
| 5 | quarantine 清单与判定脚本 | `scripts/run_runtime_tests.py`、`configs/runtime_quarantine_baseline.json`、`tests/scripts/test_run_runtime_quarantine.py` | 已知/新增/滞留/收集期错误/空清单/更新守卫/子集范围的用例绿 |
| 6 | 门禁入口与文档 | `Makefile`、`.github/workflows/lint.yml`、`tests/README.md` | `make test-runtime-baseline` 可跑；CI 独立 job；维护口径入文档 |

## 验证命令

```bash
make lint                                             # 期望 exit 0
python3 scripts/check_f811.py                          # 期望 66/66 rc=0
python3 scripts/check_async_blocking.py                # 期望 283/283 rc=0
python3 scripts/check_undefined_names.py               # 期望 0/0 rc=0
python3 -m pytest -q tests/scripts/test_ratchet_common.py tests/scripts/test_run_runtime_quarantine.py
```
