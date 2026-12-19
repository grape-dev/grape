#!/usr/bin/env python3
"""F811（redefined-while-unused）棘轮门禁（Issue #4158）。

背景：`scripts/check_duplicate_defs.py` 只看**顶层同名 def/class**，看不见 import 别名 /
局部重定义这类 F811 形态。Issue #4158 的事故是顶层同名副本覆盖，但同一类「后定义顶掉前定义」
在 ruff 里还有 72 处存量（`runtime/routes/chat.py` 9、`mgmt/routes/grape_auth.py` 8、
`mgmt/user/db.py` 5 等），此前**没有任何门禁调用** `ruff check --select F811`——
`pyproject.toml` 里的 dev 依赖只是「装了才用」，静默失效（PR #2077 复审 Optional）。

规则：当前 F811 命中数与 `configs/f811_baseline.json` 的 total 相等才 PASS，不等（上升或下降）
即 FAIL，并报「需刷新基线 + 实测值」——基线是当前实测的快照，低于基线同样说明基线未随代码刷新
（Issue #5177）。棘轮只允许减少：清零或下降后跑 `--update-baseline` 收紧，基线随之下降，
杜绝长期存量变成「反正有基线」的垃圾桶（与 `check_async_blocking.py` / `check_undefined_names.py`
同款口径）；抬升基线须显式 `--allow-increase`。

ruff 不可用时**显式失败**，不伪装成通过——门禁静默降级正是 Issue #4158 要修的病症。
可用的 ruff 有两个来源（Issue #5329）：优先当前解释器的 `python -m ruff`；若它没装
但 PATH 上有 ruff（QA 工位常见的「注入带 ruff 的 venv」部署形态），则复用 PATH 上的
可执行文件；两者都没有才 FAIL，并给出装依赖 / 换解释器 / 注入 PATH 的可操作修复指引。
同理 `ruff` 退出码在 (0, 1) 但 stdout 为空 / 非 JSON（例如 `python -m ruff` 缺模块时
rc=1、stderr=`No module named ruff`）也不得解析成「0 处命中」，一律 FAIL。
（PR #2077 合入后 DevOps 复核发现的本地假绿即此路径。）

用法：
    python3 scripts/check_f811.py                  # 校验（CI / 本地）
    python3 scripts/check_f811.py --list           # 打印全部命中明细
    python3 scripts/check_f811.py --update-baseline  # 收紧基线（命中数下降时）
    python3 scripts/check_f811.py --update-baseline --allow-increase  # 显式抬升基线
    python3 scripts/check_f811.py tests            # 指定扫描根（默认 src）

退出码契约（Issue #6518，check-all.sh 按此分类）：
    0 = 通过；1 = F811 超基线 / 基线漂移（代码违规，或执行类错误 fail-closed）；2 = ruff 环境缺失。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

# 同目录模块（ratchet_common）在「直接执行」与「按路径加载」两种入口下都要可解析
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common  # noqa: E402

NAME = "f811"
REPO = Path(__file__).resolve().parent.parent
BASELINE = REPO / "configs" / "f811_baseline.json"

# 缺 ruff 时的统一提示：既给「本解释器装依赖」也给「换/注入带 ruff 的 PATH」两条修复路径
# （Issue #5329：QA 工位解释器缺 ruff，make lint 恒红且报错不可操作）。
_MISSING_RUFF_MSG = (
    "ruff 不可用（当前解释器未安装，且 PATH 上找不到 ruff）→ 环境缺失（退出码 2，"
    "不判为代码违规）；"
    f"修复一：{sys.executable} -m pip install -e '.[dev]'"
    "（或 pip install 'ruff>=0.6,<0.18'）装到当前解释器；"
    "修复二：换用已装 ruff 的解释器/venv 运行本脚本，或把其 bin 目录加入 PATH"
    '（如 export PATH="/path/to/venv/bin:$PATH"）走 PATH 注入。'
)


class RuffMissing(RuntimeError):
    """ruff 环境缺失（解释器未装且 PATH 上无 ruff）。

    与执行类错误（ruff 崩溃 / 输出不可解析 / 0 个 Python 文件）分开：前者是环境问题，
    main() 以退出码 2 报告，调用方（check-all.sh）据此 SKIP；后者按 1 处理，fail-closed。
    """


def _rel(filename: str) -> str:
    try:
        return str(Path(filename).resolve().relative_to(REPO))
    except Exception:  # noqa: BLE001 - 绝对路径归一失败时保留原值，仍可定位
        return filename


def _key(hit: dict) -> str:
    return f"{hit['file']}:{hit['line']}"


def _ruff_module_available() -> bool:
    """当前解释器是否装有 ruff（``python -m ruff`` 路径）。"""
    return importlib.util.find_spec("ruff") is not None


def _ruff_executable() -> str | None:
    """PATH 上可解析的 ruff 可执行文件（PATH 注入路径）。

    QA 工位常用「当前解释器没装、但 PATH 上有一个带 ruff 的 venv」的部署形态；
    此时不应判缺依赖恒红，而应复用 PATH 上的 ruff（Issue #5329）。
    """
    return shutil.which("ruff")


def _ruff_available() -> bool:
    """当前环境是否可用 ruff：优先本解释器模块，其次 PATH 上的 ruff。

    门禁用 `sys.executable -m ruff` 或 PATH 上的 `ruff` 调用，可用性判定必须与
    实际调用同源：`python -m ruff` 缺模块时 rc=1、stdout 为空、stderr=`No module
    named ruff`，旧实现把 rc=1 当「有命中」再把空 stdout 解析成 0 处 → 打印
    「当前 0 / 基线 72」并 exit 0（假绿）。这里先实查，缺工具直接 FAIL。
    """
    return _ruff_module_available() or _ruff_executable() is not None


def _ruff_cmd(target: str) -> list[str]:
    """解析实际执行的 ruff 命令：解释器模块优先，PATH 注入为辅。"""
    args = ["check", "--select", "F811", "--output-format", "json",
            "--no-cache", target]
    if _ruff_module_available():
        return [sys.executable, "-m", "ruff", *args]
    exe = _ruff_executable()
    if exe:
        return [exe, *args]
    raise RuffMissing(_MISSING_RUFF_MSG)


def _count_py_files(target: str) -> int:
    """扫描根下的 Python 文件数（fail-closed 判据用，修法②）。"""
    root = Path(target)
    if not root.is_absolute():
        root = REPO / root
    return sum(1 for _ in root.rglob("*.py"))


def collect(target: str) -> list[dict]:
    """调用 ruff 收集 F811 命中；执行失败/输出不可解析一律抛错（显式失败）。"""
    if not _ruff_available():
        raise RuffMissing(_MISSING_RUFF_MSG)
    # 修法②（fail-closed）：扫描到 0 个 Python 文件说明扫描根错了（拼错路径/空目录），
    # 0 命中会被棘轮判成「未超基线 → OK」，把门禁静默短路——必须显式报错。
    if _count_py_files(target) == 0:
        raise RuntimeError(
            f"扫描到 0 个 Python 文件（{target}）→ 门禁显式失败，不伪装成通过；"
            f"确认扫描根路径存在且含 .py（默认 src）"
        )
    cmd = _ruff_cmd(target)
    try:
        proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=300)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "ruff 不可用（dev extra 未安装且 PATH 上无 ruff）→ 门禁显式失败，不跳过；"
            "修复：python3 -m pip install 'ruff>=0.6,<0.18'（或 pip install -e '.[dev]'）"
        ) from exc
    # ruff: 0 = 无命中，1 = 有命中；其它退出码是执行错误
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"ruff 执行失败 rc={proc.returncode}: {proc.stderr.strip()[:400]}")
    stdout = (proc.stdout or "").strip()
    # rc 在 (0, 1) 却没有 JSON：工具崩了（如缺模块 / 被环境拦截），绝不能当成「0 处命中」。
    if not stdout:
        raise RuntimeError(
            f"ruff 无 JSON 输出（rc={proc.returncode}）→ 门禁显式失败，不伪装成 0 处命中；"
            f"stderr: {proc.stderr.strip()[:400] or '<空>'}"
        )
    try:
        rows = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ruff 输出不是 JSON（{exc}）: {stdout[:200]}") from exc
    if not isinstance(rows, list):
        raise RuntimeError(  # noqa: TRY004 - 与 collect() 的 RuntimeError 契约一致（main 统一转 rc=1）
            f"ruff 输出不是 JSON 数组（{type(rows).__name__}）: {stdout[:200]}"
        )

    hits: list[dict] = []
    for row in rows:
        rel = _rel(row.get("filename") or row.get("file") or "")
        nested = row.get("diagnostics") or []
        if nested:  # 新版 ruff 可能按文件分组输出
            for diag in nested:
                loc = diag.get("location") or {}
                hits.append({"file": rel, "line": int(loc.get("row") or 0),
                             "code": diag.get("code") or "F811",
                             "message": diag.get("message") or ""})
        elif row.get("location"):
            loc = row.get("location") or {}
            hits.append({"file": rel, "line": int(loc.get("row") or 0),
                         "code": row.get("code") or "F811",
                         "message": row.get("message") or ""})
    return sorted(hits, key=_key)


def load_baseline() -> dict:
    if not BASELINE.exists():
        return {"total": 0, "items": []}
    try:
        return json.loads(BASELINE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 基线损坏按 0 处理（会让门禁更严，不静默放宽）
        return {"total": 0, "items": []}


def write_baseline(hits: list[dict]) -> None:
    """基线存条目快照（file:line），这样新增项能被精确指出，而不是只报「多了几处」。"""
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(
        json.dumps({"total": len(hits), "items": sorted(_key(h) for h in hits)},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target", nargs="?", default="src", help="扫描根（默认 src）")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--allow-increase", action="store_true", dest="allow_increase",
                    help="允许 --update-baseline 抬升基线（新增重定义入库的显式确认）")
    ap.add_argument("--list", action="store_true", dest="show_all")
    args = ap.parse_args()

    try:
        hits = collect(args.target)
    except RuffMissing as exc:
        print(f"SKIP F811 gate: ruff 环境缺失（退出码 2，非代码违规）→ {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"✗ F811 gate: {exc}", file=sys.stderr)
        return 1

    base = load_baseline()
    base_total = int(base.get("total") or 0)

    if args.update_baseline:
        try:
            ratchet_common.guard_update(NAME, base_total, len(hits), args.allow_increase)
        except ratchet_common.BaselineIncreaseRefused as exc:
            print(str(exc), file=sys.stderr)
            return 1
        write_baseline(hits)
        print(f"baseline updated: {len(hits)} 处（{BASELINE.relative_to(REPO)}）")
        base_total = len(hits)

    if args.show_all or args.update_baseline:
        for hit in hits:
            print(f"  {_key(hit)}  [{hit['code']}] {hit['message']}")

    base_items = set(base.get("items") or [])
    print(f"F811 gate: 当前 {len(hits)} / 基线 {base_total}（{args.target}）")

    state = ratchet_common.evaluate_drift(NAME, base_total, len(hits))
    if state == ratchet_common.DRIFT_UP:
        print(ratchet_common.emit_drift(
            NAME, base_total, len(hits), "--update-baseline --allow-increase"), file=sys.stderr)
        new = [h for h in hits if _key(h) not in base_items] if base_items else hits
        for hit in new[:20]:
            print(f"  ✗ {_key(hit)}  {hit['message']}", file=sys.stderr)
        print("修复：后定义不得静默顶掉前定义——合并为一份实现或改用别名 import。",
              file=sys.stderr)
        return 1

    if state == ratchet_common.DRIFT_DOWN:
        print(ratchet_common.emit_drift(NAME, base_total, len(hits), "--update-baseline"),
              file=sys.stderr)
        return 1

    print("OK: F811 未新增")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())