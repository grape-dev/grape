# Issue #6518 任务拆解

1. 红：测试先行
   - `tests/scripts/test_check_f811_gate.py` 缺 ruff 用例改为断言 rc=2 + 「环境缺失」文案；补 main() 0/1/2 分类用例。
   - 新增 `tests/scripts/test_check_all_interpreter_ruff.py`：解释器 fastapi+ruff 探测偏好、无齐备回退、F811 退出码分类。
2. 绿：实现
   - `scripts/check_f811.py`：`RuffMissing` 异常 + main() 分类返回 2。
   - `scripts/check-all.sh`：`_gr_pick` 双探测选择 + `_gr_f811_classify` SKIP/失败分类。
3. 回归：`python3 -m pytest -q tests/scripts/test_check_f811_gate.py tests/scripts/test_check_all_interpreter_ruff.py`；真实 ruff 在场时手跑 `python3 scripts/check_f811.py` 验证 0/1 路径不变。
