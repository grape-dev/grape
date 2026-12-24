"""随包 grape 轮子选择：取版本最高的过门轮子，不按 glob 顺序取首个（Issue #7034）。

`scripts/install-worker.sh` 是单文件下发的 shell，选择逻辑内嵌在脚本里；本用例按抽取标记
把该函数取出来在真 bash 中执行（与 step5b 抽取式守卫同款做法），因此不需要真机安装即可判定
「多轮子时装入哪个」。包内残留多个轮子（重建残留、人工落轮）时，装入哪个必须由版本决定，
不能由文件名排序决定。
"""
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "install-worker.sh"
_BLOCK_RE = re.compile(
    r"# >>> bundled-grape-wheel-pick:begin.*?\n(.*?)# <<< bundled-grape-wheel-pick:end", re.S)


def _pick(paths, tmp_path, floor="0.3.4"):
    """跑一遍被抽出的 `_grape_wheel_pick`，按输出归类。"""
    block = _BLOCK_RE.search(SCRIPT.read_text(encoding="utf-8"))
    assert block, "install-worker.sh: 抽取标记 bundled-grape-wheel-pick 缺失"
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    py = venv / "bin" / "python"
    if not py.exists():
        os.symlink(sys.executable, py)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        f'VENV={venv}\nGRAPE_CLI_MIN_VERSION="{floor}"\n{block.group(1)}\n'
        f'_grape_wheel_pick "$@"\n', encoding="utf-8")
    proc = subprocess.run(["bash", str(harness), *paths], capture_output=True, text=True,
                          check=False)
    assert proc.returncode == 0, proc.stderr
    buckets = {"PICK": [], "BELOW": [], "UNPARSED": []}
    for line in proc.stdout.splitlines():
        kind, _, arg = line.partition("\t")
        buckets[kind].append(arg)
    return buckets["PICK"], buckets["BELOW"], buckets["UNPARSED"]


def test_picks_highest_qualifying_wheel_regardless_of_order(tmp_path):
    wheels = [
        "grape-0.3.4-py3-none-any.whl",
        "grape_cli-0.3.5-py3-none-any.whl",
        "grape-0.3.10-py3-none-any.whl",      # 数值比较：0.3.10 > 0.3.5（字典序会反）
        "grape-0.1.5-py3-none-any.whl",
    ]
    picks, below, _ = _pick(wheels, tmp_path)
    assert picks == ["grape-0.3.10-py3-none-any.whl"], picks
    assert below == ["grape-0.1.5-py3-none-any.whl"], below
    assert _pick(list(reversed(wheels)), tmp_path)[0] == picks


def test_no_qualifying_wheel_degrades_to_online(tmp_path):
    picks, below, unparsed = _pick(
        ["grape-0.1.5-py3-none-any.whl", "grape-unparsable.whl"], tmp_path)
    assert picks == []                              # 过门轮子为空 → 调用方回落在线安装
    assert below == ["grape-0.1.5-py3-none-any.whl"]
    assert unparsed == ["grape-unparsable.whl"]