#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common

NAME = "f811"
REPO = Path(__file__).resolve().parent.parent
BASELINE = REPO / "configs" / "f811_baseline.json"

_MISSING_RUFF_MSG = (
    "ruff 不可用（当前解释器未安装，且 PATH 上找不到 ruff）→ 环境缺失（退出码 2，"
    "不判为代码违规）；"
    f"修复一：{sys.executable} -m pip install -e '.[dev]'"
    "（或 pip install 'ruff>=0.6,<0.18'）装到当前解释器；"
    "修复二：换用已装 ruff 的解释器/venv 运行本脚本，或把其 bin 目录加入 PATH"
    '（如 export PATH="/path/to/venv/bin:$PATH"）走 PATH 注入。'
)


class RuffMissing(RuntimeError):
    pass


def _rel(filename: str) -> str:
    try:
        return str(Path(filename).resolve().relative_to(REPO))
    except Exception:
        return filename


def _key(hit: dict) -> str:
    return f"{hit['file']}:{hit['line']}"


def _ruff_module_available() -> bool:
    return importlib.util.find_spec("ruff") is not None


def _ruff_executable() -> str | None:
    return shutil.which("ruff")


def _ruff_available() -> bool:
    return _ruff_module_available() or _ruff_executable() is not None


def _ruff_cmd(target: str) -> list[str]:
    args = ["check", "--select", "F811", "--output-format", "json",
            "--no-cache", target]
    if _ruff_module_available():
        return [sys.executable, "-m", "ruff", *args]
    exe = _ruff_executable()
    if exe:
        return [exe, *args]
    raise RuffMissing(_MISSING_RUFF_MSG)


def _count_py_files(target: str) -> int:
    root = Path(target)
    if not root.is_absolute():
        root = REPO / root
    return sum(1 for _ in root.rglob("*.py"))


def collect(target: str) -> list[dict]:
    if not _ruff_available():
        raise RuffMissing(_MISSING_RUFF_MSG)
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
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"ruff 执行失败 rc={proc.returncode}: {proc.stderr.strip()[:400]}")
    stdout = (proc.stdout or "").strip()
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
        raise RuntimeError(
            f"ruff 输出不是 JSON 数组（{type(rows).__name__}）: {stdout[:200]}"
        )

    hits: list[dict] = []
    for row in rows:
        rel = _rel(row.get("filename") or row.get("file") or "")
        nested = row.get("diagnostics") or []
        if nested:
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
    except Exception:
        return {"total": 0, "items": []}


def write_baseline(hits: list[dict]) -> None:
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
