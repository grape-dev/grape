from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common

NAME = "runtime-quarantine"
REPO = Path(__file__).resolve().parent.parent
DEFAULT_QUARANTINE = REPO / "configs" / "runtime_quarantine_baseline.json"
DEFAULT_PATHS = ["tests/runtime"]
SUMMARY_PREFIX = "RUNTIME-QUARANTINE-RESULT"


def _nodeid_key(case: ElementTree.Element) -> str:
    classname = (case.get("classname") or "").strip()
    name = (case.get("name") or "").strip()
    if classname:
        return f"{classname}::{name}"
    return name


def _parse_junit(xml_path: Path) -> tuple[set[str], set[str], list[str], int]:
    tree = ElementTree.parse(xml_path)
    failed: set[str] = set()
    observed: set[str] = set()
    errors: list[str] = []
    passed = 0
    for case in tree.iter("testcase"):
        broken = case.find("failure") is not None or case.find("error") is not None
        if broken and not (case.get("classname") or "").strip():
            errors.append((case.get("name") or "<unknown>").strip())
            continue
        key = _nodeid_key(case)
        observed.add(key)
        if broken:
            failed.add(key)
        elif case.find("skipped") is None:
            passed += 1
    return failed, observed, errors, passed


def _display(path: Path) -> str:
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def load_quarantine(path: Path) -> dict:
    if not path.exists():
        print(f"⚠️ quarantine 清单不存在（{_display(path)}）：按空清单判定，"
              f"任何失败都算新增", file=sys.stderr)
        return {"schema_version": 1, "generated_at": "", "note": "", "tests": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"quarantine 清单顶层不是 JSON 对象（{_display(path)}）")
    if not isinstance(raw.get("tests"), list):
        raise ValueError(f"quarantine 清单 tests 字段不是数组（{_display(path)}）")
    return raw


def write_quarantine(path: Path, failed: set[str], observed: set[str],
                     previous: dict) -> None:
    prev: dict[str, dict] = {}
    for row in previous.get("tests") or []:
        if isinstance(row, dict) and row.get("nodeid"):
            prev[str(row["nodeid"])] = row
    today = time.strftime("%Y-%m-%d")
    rows = []
    for nodeid in sorted(failed | (set(prev) - observed)):
        old = prev.get(nodeid) or {}
        rows.append({
            "nodeid": nodeid,
            "reason": old.get("reason") or "首次入库（--update-quarantine 自动采集）",
            "tracking_issue": old.get("tracking_issue") or "",
            "added_at": old.get("added_at") or today,
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "note": "tests/runtime 基线已知失败；条目只允许减少，新增需显式 --allow-increase",
        "tests": rows,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_pytest(paths: list[str], extra: list[str], xml_path: Path) -> int:
    cmd = [sys.executable, "-m", "pytest", "--continue-on-collection-errors",
           f"--junitxml={xml_path}", *extra, *paths]
    print(f">>> {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=REPO).returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="*", default=DEFAULT_PATHS, help="测试路径（默认 tests/runtime）")
    ap.add_argument("--quarantine", default=str(DEFAULT_QUARANTINE),
                    help="quarantine 清单路径（默认 configs/runtime_quarantine_baseline.json）")
    ap.add_argument("--update-quarantine", action="store_true", dest="update")
    ap.add_argument("--allow-increase", action="store_true", dest="allow_increase",
                    help="允许 --update-quarantine 增加条目（新增失败入库的显式确认）")
    args, extra = ap.parse_known_args()

    quarantine_path = Path(args.quarantine)
    if not quarantine_path.is_absolute():
        quarantine_path = REPO / quarantine_path
    try:
        previous = load_quarantine(quarantine_path)
        known = {str(row.get("nodeid")) for row in previous.get("tests") or []
                 if isinstance(row, dict) and row.get("nodeid")}
    except (ValueError, json.JSONDecodeError) as exc:
        if not args.update:
            print(f"✗ {NAME}: {exc}；需刷新清单（--update-quarantine）", file=sys.stderr)
            return 1
        print(f"⚠️ {NAME}: 清单不可解析（{exc}）→ --update-quarantine 以空清单重建"
              f"（新增条目仍须 --allow-increase）", file=sys.stderr)
        previous = {"schema_version": 1, "generated_at": "", "note": "", "tests": []}
        known = set()

    xml_path = Path(tempfile.mkdtemp(prefix="runtime-quarantine-")) / "junit.xml"
    rc = _run_pytest(args.paths, extra, xml_path)
    if not xml_path.exists():
        print(f"✗ {NAME}: pytest 未产出 junit 报告（rc={rc}）→ 门禁显式失败，不判为通过",
              file=sys.stderr)
        return 1

    failed, observed, errors, passed = _parse_junit(xml_path)
    new = sorted(failed - known)
    stale = sorted((known & observed) - failed)
    unobserved = len(known - observed)

    if args.update:
        if errors:
            print(f"✗ {NAME}: {len(errors)} 处收集期错误（模块无法导入 = 环境缺依赖）→ "
                  f"拒绝以不完整采集重建清单", file=sys.stderr)
            for name in errors[:40]:
                print(f"  ! {name}", file=sys.stderr)
            print(SUMMARY_PREFIX + " " + json.dumps({
                "known": len(failed) - len(new), "new": len(new),
                "stale": len(stale), "passed": passed, "errors": len(errors),
                "unobserved": unobserved,
            }, ensure_ascii=False, separators=(",", ":")))
            return 1
        try:
            ratchet_common.guard_update_items(NAME, set(new), args.allow_increase)
        except ratchet_common.BaselineIncreaseRefused as exc:
            print(str(exc), file=sys.stderr)
            return 1
        write_quarantine(quarantine_path, failed, observed, previous)
        print(f"quarantine updated: {len(failed | (known - observed))} 条"
              f"（{_display(quarantine_path)}）")
        for nodeid in new:
            print(f"  + {nodeid}")
        for nodeid in stale:
            print(f"  - {nodeid}")
        print(SUMMARY_PREFIX + " " + json.dumps({
            "known": len(failed) - len(new), "new": len(new),
            "stale": len(stale), "passed": passed, "errors": len(errors),
            "unobserved": unobserved,
        }, ensure_ascii=False, separators=(",", ":")))
        return 0

    print(f"runtime quarantine: 已知失败 {len(failed) - len(new)} / 新增 {len(new)} / "
          f"清单滞留 {len(stale)} / 通过 {passed}")
    if unobserved:
        print(f"清单中 {unobserved} 条不在本次收集范围内（子集运行）→ 不判滞留、不删条目")

    initialized = bool(known)
    if not initialized:
        print(f"⚠️ {NAME}: quarantine 清单未初始化（0 条）→ 本次跳过新增/滞留判定："
              f"在能跑通 tests/runtime 的环境执行 --update-quarantine 落盘快照后本门禁才生效；"
              f"当前实测失败 {len(failed)} 处", file=sys.stderr)

    if new:
        print(f"✗ {NAME}: {len(new)} 处不在清单内的新增失败（基线既有失败已 quarantine）：",
              file=sys.stderr)
        for nodeid in new[:40]:
            print(f"  ✗ {nodeid}", file=sys.stderr)
    if stale:
        print(f"✗ {NAME}: 清单中 {len(stale)} 条在本次收集范围内已不再失败"
              f"（已修复/被跳过/改名）→ 需收紧 quarantine"
              f"（--update-quarantine 移除已修复项）：", file=sys.stderr)
        for nodeid in stale[:40]:
            print(f"  ! {nodeid}", file=sys.stderr)
    if errors:
        print(f"✗ {NAME}: {len(errors)} 处收集期错误（模块无法导入 = 环境缺依赖，不入清单）：",
              file=sys.stderr)
        for name in errors[:40]:
            print(f"  ! {name}", file=sys.stderr)

    print(SUMMARY_PREFIX + " " + json.dumps({
        "known": len(failed) - len(new), "new": len(new),
        "stale": len(stale), "passed": passed, "errors": len(errors),
        "unobserved": unobserved,
        "initialized": 1 if initialized else 0,
    }, ensure_ascii=False, separators=(",", ":")))
    if not initialized:
        return 1 if errors else 0
    return 1 if (new or stale or errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
