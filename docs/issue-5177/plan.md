# Issue #5177 · 方案设计

## 漂移判定收进一处

`scripts/ratchet_common.py` 收漂移判定与更新守卫，各棘轮与 quarantine 脚本都调它，避免各写一套
「多了几处 / 少了几处」的文案与阈值：

- `evaluate_drift(name, baseline_total, measured_total)` → `ok | drift_up | drift_down`；
- `emit_drift(name, baseline_total, measured_total, update_hint)` → 单行报错，含基线、实测、
  刷新命令与 `实测值=`；
- `guard_update(name, baseline_total, measured_total, allow_increase)`：实测高于基线且未带
  `--allow-increase` 时抛 `BaselineIncreaseRefused`。抬升基线等于豁免，必须显式确认。
- `guard_update_items(name, added, allow_increase)`：名单式基线按新增条目判，条目总数相等
  （一处修复配一处新增）同样要 `--allow-increase`。

计数式棘轮据此改造：`--update-baseline` 先过守卫再落盘；随后按漂移判定退出——上升列出不在基线
快照里的条目（`file:line` 精确到项），下降报「需刷新基线（--update-baseline）」并要求收紧。
`check_f811.py` 保留退出码契约（1 = 违规/漂移，2 = ruff 环境缺失），`check-all.sh` 的分类不变。

## tests/runtime 已知失败清单

`scripts/run_runtime_tests.py` 跑 pytest 并解析 junit xml（`--junitxml`），按清单键判定：

| 分类 | 判定 | 结果 |
|---|---|---|
| 已知 | 失败键 ∈ 清单 | 不判红 |
| 新增 | 失败键 ∉ 清单 | exit 1，逐条列出 |
| 滞留 | 清单键在本次收集范围内未失败 | exit 1，报「需收紧 quarantine」 |

清单键取自 junitxml 的 `classname`，形如 `tests.runtime.test_a::test_b`（点号模块路径），与
pytest CLI 的路径式 nodeid 不是同一写法。滞留只在本次收集到的键范围内判：只跑子集时，清单里
没跑到的条目不算滞留。

收集期错误（模块 import 失败，junit 里没有 classname）不入清单：那是环境缺依赖而不是「基线
已知失败」，一律 fail-closed。清单为空时只跳过新增/滞留判定（摘要 `"initialized":0`）——空
清单下每处失败都会被算成新增，判红等于把整支套件的现状算在本任务头上；收集期错误与清单
内容无关，空清单下照样判红；落盘快照后转入严格判定。

`--update-quarantine` 以本次实测失败重建清单，只保留既有条目的 `reason/tracking_issue/added_at`，
本次未收集到的条目原样保留；新增键非空即过 `guard_update_items` 要求 `--allow-increase`（条目
总数相等不代表清单没变）。末行固定输出 `RUNTIME-QUARANTINE-RESULT {...}` 供机读。

## 门禁接线

- `make lint` 保持纯静态门禁不变，新增 `make test-runtime-baseline` 单独入口。
- `.github/workflows/lint.yml` 增独立 job（万级用例不能塞进 20 分钟的 lint job）。

## 基线刷新

- `configs/f811_baseline.json` 72 → 66（实测下降，`--update-baseline` 收紧）。
- `configs/async_blocking_baseline.json` 282 → 287（实测上升，走 `--allow-increase`）：实测多出的
  5 处全在运行态 `src`——`issue_resume.py:26`、`metric_rollup.py` 两处、`event_store.py`、
  `event_pipeline.py`；本任务不改运行态代码。
- `configs/undefined_names_baseline.json` 保持 0。

## 测试 seam

- `scripts/ratchet_common.py`：纯函数，直接断言漂移判定与守卫拒绝。
- `scripts/run_runtime_tests.py`：替身只替换「跑 pytest」这一步（写 junit xml），分类/退出码/
  摘要行走脚本真实实现，覆盖已知、新增、滞留、收集期错误（含空清单态）、空清单只跳过新增/
  滞留判定、更新守卫与子集范围。
