# Issue #6518 方案设计

## 改动点

1. `scripts/check_f811.py`
   - 新增 `RuffMissing(RuntimeError)`：`collect()` 入口与 `_ruff_cmd()` 的「ruff 不可用」路径改抛该异常；其余执行类错误仍为 `RuntimeError`。
   - `main()` 捕获顺序 `RuffMissing` → `RuntimeError`：前者 stderr 打印含「环境缺失 / SKIP」的文案并返回 2；后者保持返回 1。
   - 退出码契约写进模块 docstring：0=通过 / 1=F811 超基线 / 2=ruff 环境缺失。

2. `scripts/check-all.sh`
   - 解释器选择抽为 `_gr_pick`：候选先按 `import fastapi` + `-m ruff --version` 双探测找齐备者；无齐备者退回首个可 import fastapi 者。全不可用仍 fail-loud。
   - F811 步骤抽为 `_gr_f811_classify`：0=PASS；1=失败中断（fail-closed）；2=打印醒目 `[SKIP]` 并继续后续 tests/js。
   - 两函数带 `>>> …:begin/end` 标记，供测试提取执行（脚本主体不可整跑：F811 前有大量其他守卫）。

## 测试 seam

- `tests/scripts/test_check_f811_gate.py`：更新缺 ruff 用例断言 rc=2 + 可区分文案；补 0/1/2 三态分类断言。
- 新增 `tests/scripts/test_check_all_interpreter_ruff.py`：用 sed 提取 `check-all.sh` 标记段，以假解释器（假 fastapi/假 ruff 可执行文件）验证「齐备者优先、无齐备退回 fastapi-only、全缺空输出」与「F811 退出码 0/1/2 分类」。

## 兼容性

- `RuffMissing` 是 `RuntimeError` 子类：既有 `pytest.raises(RuntimeError)` 用例不破。
- 解释器选择退化路径只影响「齐备者不存在」时的选择，与旧实现等价。
