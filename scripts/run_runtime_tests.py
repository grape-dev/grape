#!/usr/bin/env python3
"""tests/runtime 既有失败的机读基线（quarantine 清单）。

`tests/runtime` 有一批与运行态/环境相关的既有失败，`make lint` 不跑这批用例。清单把
基线已知失败钉成快照，门禁据此区分「基线既有失败」与「本任务引入的失败」，不必整支
拒跑，也不会在 CI 里常驻红被当成噪声。

本脚本把既有失败记进 `configs/runtime_quarantine_baseline.json`（与
`configs/*_baseline.json` 同款命名），再按本次实测与清单的关系判定：

- 失败键在清单内 → 已知基线失败，不判红；
- 失败键不在清单内 → 本任务新增失败，exit 1 并逐条列出；
- 清单内的键在本次收集范围内不再失败 → 已修复项滞留清单，exit 1 报「需收紧 quarantine」；
- 收集期错误（模块 import 失败，junit 里没有可定位的用例键）→ 不入清单，fail-closed 判红。

清单是「只允许收紧」的一侧：滞留条目必须移除，否则清单永远停在旧快照。滞留只在本次
收集到的键范围内判定——只跑子集时，清单里没跑到的条目既不算滞留，也不会被
`--update-quarantine` 删除。

`--update-quarantine` 以本次实测失败重建清单，新增键须显式 `--allow-increase`：条目总数
相等不代表清单没变（一处修复配一处新增），按总数判定等于放行全新失败。收集期错误下不重建
清单并 exit 1——缺依赖的采集不完整，不能当快照。清单不可解析时同样以空清单重建
（校验路径对损坏清单 fail-closed，报错指引的恢复入口必须可达）。

清单为空时只跳过「新增/滞留」判定（摘要行 `"initialized":0` 且 stderr 明示）：空清单下
每处失败都会被算成「新增」，判红等于把整支套件的现状算在本任务头上。收集期错误与清单
不可解析与清单内容无关，空清单下同样 fail-closed。落盘快照后转入严格判定，新增与滞留
一律 exit 1。

输出末行固定为可机读摘要：`RUNTIME-QUARANTINE-RESULT {"known":n,"new":n,"stale":n,"passed":n,"errors":n,"unobserved":n,"initialized":0|1}`。

用法：
    python3 scripts/run_runtime_tests.py                        # 默认 tests/runtime
    python3 scripts/run_runtime_tests.py tests/runtime -x       # 透传 pytest 参数
    python3 scripts/run_runtime_tests.py --update-quarantine    # 以本次实测失败重建清单
    python3 scripts/run_runtime_tests.py --update-quarantine --allow-increase  # 显式扩容

退出码：0 = 无新增失败且清单无滞留（清单未初始化时还要求无收集期错误）；1 = 新增失败 /
清单过期 / 收集期错误 / 执行失败（fail-closed）。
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


def _nodeid_key(case: ElementTree.Element) -> str:
    """junit testcase → 清单键 `<classname>::<name>`。

    junitxml 的 classname 是点号模块路径（`tests.runtime.test_a`），因此键形如
    `tests.runtime.test_a::test_b`，与 pytest CLI 的路径式 nodeid
    `tests/runtime/test_a.py::test_b` 不是同一写法：清单只能与 junit 产物互认。
    """
    classname = (case.get("classname") or "").strip()
    name = (case.get("name") or "").strip()
    if classname:
        return f"{classname}::{name}"
    return name


def _parse_junit(xml_path: Path) -> tuple[set[str], set[str], list[str], int]:
    """返回 (失败键集合, 本次收集到的键集合, 收集期错误标识, 通过用例数)。

    收集期错误的 junit testcase 只有文件路径（无 classname），无法作为可复跑的键，单独列出。
    收集到的键含失败、通过与被跳过用例：判定滞留要知道「本次跑到了哪些用例」。
    """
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
    if not isinstance(raw, dict):
        raise ValueError(f"quarantine 清单顶层不是 JSON 对象（{_display(path)}）")
    if not isinstance(raw.get("tests"), list):
        raise ValueError(f"quarantine 清单 tests 字段不是数组（{_display(path)}）")
    return raw


def write_quarantine(path: Path, failed: set[str], observed: set[str],
                     previous: dict) -> None:
    """以本次实测失败重建清单；既有条目的 reason/tracking_issue/added_at 原样保留。

    本次未收集到的条目原样保留：子集运行不能把清单里没跑到的用例当成已修复删掉。
    """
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
        # 清单不可信任只能废弃重建：--update-quarantine 以空清单落盘，失败条目即新增，
        # 仍须 --allow-increase——校验路径对损坏清单 fail-closed，恢复入口必须可达。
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
    # 只判本次收集到的键：子集运行没跑到的条目无从判定是否已修复，既不算滞留也不删。
    stale = sorted((known & observed) - failed)
    unobserved = len(known - observed)

    if args.update:
        # 缺依赖的采集不完整：落盘会把整支未收集到的用例当成「不存在」，快照失去基线意义。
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

    # 空清单 = 还没人跑过 --update-quarantine 落盘基线快照。此时「新增失败」与「基线既有失败」
    # 无法区分，硬判红等于把整支 tests/runtime 的现状当成本任务引入；只报采集结果并要求初始化。
    # 收集期错误与清单内容无关（模块导入失败说明环境缺依赖），空清单下同样判红。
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
