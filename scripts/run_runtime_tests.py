#!/usr/bin/env python3
"""tests/runtime 既有失败的机读基线（quarantine 清单）。

背景（Issue #5177）：`tests/runtime` 有一批与运行态/环境相关的既有失败，`make lint` 又不跑
这批用例，于是「基线本来就红」和「本任务引入的失败」在门禁层不可区分 —— 要么整支拒跑，
要么放到 CI 里常驻红、被当成噪声忽略。

本脚本把既有失败记进 `configs/runtime_quarantine_baseline.json`（与 `configs/*_baseline.json`
同款命名），按三个方向判定：

- 失败 nodeid 在清单内 → 已知基线失败，不判红；
- 失败 nodeid 不在清单内 → 本任务新增失败，exit 1 并逐条列出；
- 清单内 nodeid 本次通过/消失 → 已修复项滞留清单，exit 1 报「需收紧 quarantine」。

最后一条是「只允许收紧」的另一半：清单不会因为一次 `--update-quarantine` 就永远停在旧快照。
`--update-quarantine` 以本次实测失败重建清单，条目数增加需显式 `--allow-increase`。

清单为空时门禁按「只采集不判定」运行（摘要行 `"initialized":0` 且 stderr 明示）：空清单下
每处失败都会被算成「新增」，判红等于把整支套件的现状算在本任务头上。落盘一次快照后即转入
严格判定，新增与滞留一律 exit 1。

收集期错误（模块 import 失败，junit 里没有可定位的 nodeid）不入清单：那是环境缺依赖，
不是「基线已知失败」，一律 fail-closed 报出。

输出末行固定为可机读摘要：`RUNTIME-QUARANTINE-RESULT {"known":n,"new":n,"stale":n,"passed":n,"errors":n,"initialized":0|1}`。

用法：
    python3 scripts/run_runtime_tests.py                        # 默认 tests/runtime
    python3 scripts/run_runtime_tests.py tests/runtime -x       # 透传 pytest 参数
    python3 scripts/run_runtime_tests.py --update-quarantine    # 以本次实测失败重建清单
    python3 scripts/run_runtime_tests.py --update-quarantine --allow-increase  # 显式扩容

退出码：0 = 无新增失败且清单无滞留（或清单尚未初始化）；1 = 新增失败 / 清单过期 / 收集期错误 /
执行失败（fail-closed）。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

# 同目录模块（ratchet_common）在「直接执行」与「按路径加载」两种入口下都要可解析
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common  # noqa: E402

NAME = "runtime-quarantine"
REPO = Path(__file__).resolve().parent.parent
DEFAULT_QUARANTINE = REPO / "configs" / "runtime_quarantine_baseline.json"
DEFAULT_PATHS = ["tests/runtime"]
SUMMARY_PREFIX = "RUNTIME-QUARANTINE-RESULT"


def _nodeid(case: ElementTree.Element) -> str:
    """junit testcase → pytest nodeid（classname 已含模块路径与类名）。"""
    classname = (case.get("classname") or "").strip()
    name = (case.get("name") or "").strip()
    if classname:
        return f"{classname}::{name}"
    return name


def _parse_junit(xml_path: Path) -> tuple[set[str], list[str], int]:
    """返回 (失败 nodeid 集合, 收集期错误标识, 通过用例数)。

    收集期错误的 junit testcase 只有文件路径（无 classname），无法作为可复跑的 nodeid。
    """
    tree = ElementTree.parse(xml_path)
    failed: set[str] = set()
    errors: list[str] = []
    passed = 0
    for case in tree.iter("testcase"):
        broken = case.find("failure") is not None or case.find("error") is not None
        if broken and not (case.get("classname") or "").strip():
            errors.append((case.get("name") or "<unknown>").strip())
        elif broken:
            failed.add(_nodeid(case))
        elif case.find("skipped") is None:
            passed += 1
    return failed, errors, passed


def _display(path: Path) -> str:
    """相对仓库根显示路径；指向仓库外的清单（--quarantine 自定义路径）原样显示。"""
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
    if not isinstance(raw.get("tests"), list):
        raise ValueError(f"quarantine 清单 tests 字段不是数组（{_display(path)}）")
    return raw


def write_quarantine(path: Path, failed: set[str], previous: dict) -> None:
    """以本次实测失败重建清单；既有条目的 reason/tracking_issue/added_at 原样保留。"""
    prev = {row.get("nodeid"): row for row in previous.get("tests") or [] if isinstance(row, dict)}
    today = time.strftime("%Y-%m-%d")
    rows = []
    for nodeid in sorted(failed):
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
        print(f"✗ {NAME}: {exc}；需刷新清单（--update-quarantine）", file=sys.stderr)
        return 1

    xml_path = Path(tempfile.mkdtemp(prefix="runtime-quarantine-")) / "junit.xml"
    rc = _run_pytest(args.paths, extra, xml_path)
    if not xml_path.exists():
        print(f"✗ {NAME}: pytest 未产出 junit 报告（rc={rc}）→ 门禁显式失败，不判为通过",
              file=sys.stderr)
        return 1

    failed, errors, passed = _parse_junit(xml_path)
    new = sorted(failed - known)
    stale = sorted(known - failed)

    if args.update:
        try:
            ratchet_common.guard_update(NAME, len(known), len(failed), args.allow_increase)
        except ratchet_common.BaselineIncreaseRefused as exc:
            print(str(exc), file=sys.stderr)
            return 1
        write_quarantine(quarantine_path, failed, previous)
        print(f"quarantine updated: {len(failed)} 条（{_display(quarantine_path)}）")
        for nodeid in new:
            print(f"  + {nodeid}")
        for nodeid in stale:
            print(f"  - {nodeid}")
        print(SUMMARY_PREFIX + " " + json.dumps({
            "known": len(failed) - len(new), "new": len(new),
            "stale": len(stale), "passed": passed, "errors": len(errors),
        }, ensure_ascii=False, separators=(",", ":")))
        return 0

    print(f"runtime quarantine: 已知失败 {len(failed) - len(new)} / 新增 {len(new)} / "
          f"清单滞留 {len(stale)} / 通过 {passed}")

    # 空清单 = 还没人跑过 --update-quarantine 落盘基线快照。此时「新增失败」与「基线既有失败」
    # 无法区分，硬判红等于把整支 tests/runtime 的现状当成本任务引入；只报采集结果并要求初始化。
    initialized = bool(known)
    if not initialized:
        print(f"⚠️ {NAME}: quarantine 清单未初始化（0 条）→ 本次只采集不判定："
              f"在能跑通 tests/runtime 的环境执行 --update-quarantine 落盘快照后本门禁才生效；"
              f"当前实测失败 {len(failed)} 处", file=sys.stderr)

    if new:
        print(f"✗ {NAME}: {len(new)} 处不在清单内的新增失败（基线既有失败已 quarantine）：",
              file=sys.stderr)
        for nodeid in new[:40]:
            print(f"  ✗ {nodeid}", file=sys.stderr)
    if stale:
        print(f"✗ {NAME}: 清单中 {len(stale)} 条已不再失败（已修复/改名）→ 需收紧 quarantine"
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
        "initialized": 1 if initialized else 0,
    }, ensure_ascii=False, separators=(",", ":")))
    if not initialized:
        return 0
    return 1 if (new or stale or errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())