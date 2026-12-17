"""未定义名棘轮（QA G6）：门禁此前对 undefined name 零可见性。

背景：一次机械重构把 `db.cursor()` 批量替换成 `_rt_db.cursor()`，拼出 `__rt_db`、`_sm__mg_db`
这类从未赋值的名字共 44 处；每处都在 except 里被吞成静默失败（事件派发失能、OAuth 回退到旧路径）。
静态检查当时不在门禁里，所以问题一路带到 PR 复审。

本脚本把 undefined name 计数钉成基线：基线计数与实测不等（上升或下降）都失败并报「需刷新基线」
—— 只比「不高于基线」时，基线陈旧会把新增违规伪装成通过，把已修掉的存量伪装成正常。
棘轮只往下走：`--update` 不得抬升基线，抬升须显式 `--allow-increase`；基线文件不可解析时
`--update` 以空基线（0）重建——校验路径对损坏基线 fail-closed，恢复入口必须可达。
优先用 ruff（快），其次 pyflakes；两者都不可用时**跳过并明确打印**（不让工具缺失伪装成全绿）。

用法：
    python3 scripts/check_undefined_names.py             # 校验（CI/门禁）
    python3 scripts/check_undefined_names.py --update    # 收紧基线到当前值
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

# 同目录模块（ratchet_common）在「直接执行」与「按路径加载」两种入口下都要可解析
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common  # noqa: E402

NAME = "undefined-names"
ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "configs" / "undefined_names_baseline.json"
TARGETS = ["src"]


def _run(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300)
        return out.stdout + out.stderr
    except Exception:
        return None


def _count() -> tuple[int, str, list[str]]:
    """返回 (未定义名处数, 使用的工具名, 命中明细)。"""
    if shutil.which("ruff"):
        raw = _run(["ruff", "check", "--select", "F821", "--no-cache", *TARGETS])
        if raw is not None:
            # ruff 现代输出：`F821 Undefined name `x``；旧输出：`F821 undefined name 'x'`
            hits = [ln for ln in raw.splitlines() if "F821" in ln]
            return len(hits), "ruff", hits
    py = shutil.which("pyflakes") or (str(Path(sys.executable).parent / "pyflakes")
                                     if (Path(sys.executable).parent / "pyflakes").exists() else "")
    if py:
        raw = _run([py, *TARGETS])
        if raw is not None:
            hits = [ln for ln in raw.splitlines() if re.search(r"undefined name", ln)]
            return len(hits), "pyflakes", hits
    return -1, "", []


def load_baseline() -> int | None:
    """读基线计数；文件缺失按 0（显式提示），不可解析返回 None（基线不可信，判失败）。"""
    if not BASELINE.exists():
        print(f"⚠️ 基线文件不存在（{BASELINE.relative_to(ROOT)}）：按 0 判定，"
              f"请用 --update 落盘基线", file=sys.stderr)
        return 0
    try:
        return int(json.loads(BASELINE.read_text(encoding="utf-8"))["undefined_names"])
    except Exception as exc:  # noqa: BLE001 - 基线损坏不能回退成 0 静默放行
        print(f"✗ {NAME}: 基线文件不可解析（{BASELINE.relative_to(ROOT)}）: {exc}；"
              f"需刷新基线（--update）", file=sys.stderr)
        return None


def main() -> int:
    current, tool, hits = _count()
    if current < 0:
        print("undefined-name ratchet: 跳过（ruff / pyflakes 均不可用）")
        return 0

    baseline = load_baseline()
    if baseline is None:
        if "--update" not in sys.argv:
            return 1
        # 基线不可信任只能废弃重建：--update 按空基线（0）落盘，当前计数非 0 仍须 --allow-increase。
        print(f"⚠️ {NAME}: 基线不可解析 → --update 以空基线（0）重建", file=sys.stderr)
        baseline = 0

    if "--update" in sys.argv:
        try:
            ratchet_common.guard_update(NAME, baseline, current, "--allow-increase" in sys.argv)
        except ratchet_common.BaselineIncreaseRefused as exc:
            print(str(exc), file=sys.stderr)
            return 1
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps({"undefined_names": current,
                                        "tool": tool,
                                        "note": "棘轮基线：只允许下降；收紧请重跑 --update"},
                                       indent=2, ensure_ascii=False) + "\n")
        print(f"undefined-name ratchet: 基线已更新为 {current}（{tool}）")
        baseline = current

    print(f"undefined-name ratchet: 当前 {current} / 基线 {baseline}（{tool}）")
    state = ratchet_common.evaluate_drift(NAME, baseline, current)
    if state == ratchet_common.DRIFT_UP:
        print(ratchet_common.emit_drift(NAME, baseline, current, "--update --allow-increase"),
              file=sys.stderr)
        print(f"\n✗ 新增 {current - baseline} 处未定义名（棘轮只允许下降）：", file=sys.stderr)
        for ln in hits[:20]:
            print("  " + ln, file=sys.stderr)
        return 1
    if state == ratchet_common.DRIFT_DOWN:
        print(ratchet_common.emit_drift(NAME, baseline, current, "--update"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
