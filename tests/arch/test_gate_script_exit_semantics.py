"""门禁脚本「没真正执行」时不得返回 0。

这是 `tests/arch` 之外的第二类门禁：`scripts/check_*.py`。它们同样会出现
「看起来在守、其实什么都没查」的状态，而且比 `tests/arch` 更难发现——pytest
至少会把 skip 记成 1 skipped，脚本只回一个退出码给 shell。

已发现四处（见 issue）：

  - `check_table_ownership_residency.py`  无 DSN → 0（本文件钉住，改为 3）
  - `check_grape_cli_drift.py`            无 CLI → 0（文档已写明是 SKIP，待决策）
  - `check_write_channel_coverage.py`     `--check` 无人调用，产物已漂移
  - `scripts/check-all.sh`                第 7 行 `|| exit 1`，后面 30+ 个检查没跑过

这里只钉第一条的语义：**0 只能表示「查过了，干净」。**
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_table_ownership_residency.py"


def _load():
    spec = importlib.util.spec_from_file_location("_table_residency", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clean_env() -> dict:
    """剥掉 GRAPE_DSN_*，让「一个域都没配」这件事是确定的，不受 CI 环境影响。"""
    return {k: v for k, v in os.environ.items() if not k.startswith("GRAPE_DSN_")}


def test_without_any_dsn_it_does_not_report_success():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(REPO), env=_clean_env(), capture_output=True, text=True, timeout=180)
    assert proc.returncode != 0, (
        "没有任何域 DSN 时脚本返回了 0：这次一张表都没比对过，"
        "调用方的 `|| exit 1` 会把它当成通过。\n"
        f"stdout:\n{proc.stdout}")
    assert proc.returncode == 3, (
        f"未执行应返回 3（与 0 通过 / 1 有缺失 / 2 连不上库 区分），实际 {proc.returncode}")
    assert "未执行" in proc.stdout, proc.stdout


def test_exit_zero_means_actually_compared_and_clean():
    mod = _load()
    manifest = {"tables": {"grape_t_demo": "mgmt"}}
    report = mod.check(manifest, ("mgmt",),
                       lambda _d: "mysql://u:p@127.0.0.1:3306/grape_mgmt",
                       lambda _dsn, _db: {"grape_t_demo"})
    assert report["applicable"] is True
    assert mod.exit_code(report) == 0, (
        "真正比对过且没有未归类缺失时应当返回 0，否则这道门禁就没法当门禁用了")


def test_unclassified_missing_still_fails():
    mod = _load()
    manifest = {"tables": {"grape_t_demo": "mgmt"}}
    report = mod.check(manifest, ("mgmt",),
                       lambda _d: "mysql://u:p@127.0.0.1:3306/grape_mgmt",
                       lambda _dsn, _db: set())
    assert mod.exit_code(report) == 1, (
        "归属库里查不到、又没有豁免声明的表必须报 1，不能被「未执行」的改动带偏")
