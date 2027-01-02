from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common

NAME = "undefined-names"
ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "configs" / "undefined_names_baseline.json"
# scripts/ 与 src/ 同属「跑起来才算数」的代码面：`scripts/` 下的门禁脚本自己带未定义名
# 时，崩掉的是门禁而不是业务，比业务缺一个变量更难被发现（issue #176）。基线是 0，
# 所以并入 scripts/ 不会抬高上限。
TARGETS = ["src", "scripts"]


def _run(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300)
        return out.stdout + out.stderr
    except Exception:
        return None


def _is_undefined_name_hit(line: str) -> bool:
    """只认真 F821。

    pyflakes 对 `from x import *` 报的是 `'from y import *' used; unable to detect
    undefined names` —— 里面含 "undefined name" 子串却根本不是未定义名，用子串匹配
    就会把两行 star-import 噪声算成 2 处违约、把 0 基线顶成 DRIFT_UP；而 ruff 的
    `--select F821` 不算这两行。同一份代码两个工具算出两个数，棘轮就不可复算了。
    """
    if "unable to detect undefined names" in line:
        return False
    return "undefined name" in line


def _count() -> tuple[int, str, list[str]]:
    if shutil.which("ruff"):
        raw = _run(["ruff", "check", "--select", "F821", "--no-cache", *TARGETS])
        if raw is not None:
            hits = [ln for ln in raw.splitlines() if "F821" in ln]
            return len(hits), "ruff", hits
    py = shutil.which("pyflakes") or (str(Path(sys.executable).parent / "pyflakes")
                                     if (Path(sys.executable).parent / "pyflakes").exists() else "")
    if py:
        raw = _run([py, *TARGETS])
        if raw is not None:
            hits = [ln for ln in raw.splitlines() if _is_undefined_name_hit(ln)]
            return len(hits), "pyflakes", hits
    return -1, "", []


def load_baseline() -> int | None:
    if not BASELINE.exists():
        print(f"⚠️ 基线文件不存在（{BASELINE.relative_to(ROOT)}）：按 0 判定，"
              f"请用 --update 落盘基线", file=sys.stderr)
        return 0
    try:
        return int(json.loads(BASELINE.read_text(encoding="utf-8"))["undefined_names"])
    except Exception as exc:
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
