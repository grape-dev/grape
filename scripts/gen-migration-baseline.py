#!/usr/bin/env python3
import argparse
import json
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
BASELINE = REPO / "tests" / "arch" / "migration_versions_baseline.json"


def load_registry():
    sys.path.insert(0, str(REPO))
    import src.api.db_setup as db_setup

    return [(m.version, m.name) for m in db_setup._MIGRATIONS]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="覆盖基线文件（仅发布时执行）")
    args = ap.parse_args()

    pairs = load_registry()
    versions = {v: n for v, n in sorted(pairs)}
    dup = [v for v in versions if sum(1 for vv, _ in pairs if vv == v) > 1]

    print(f"注册表: {len(pairs)} 条，唯一版本号: {len(versions)}，重复: {sorted(set(dup)) or '无'}")
    if not args.write:
        if BASELINE.exists():
            base = json.loads(BASELINE.read_text(encoding="utf-8"))
            bv = base.get("versions") or {}
            renamed = [v for v in bv if v in versions and versions[v] != bv[v]]
            unknown = sorted(v for v in versions if v not in bv)
            print(f"基线: {len(bv)} 条，max={base.get('max_version')}")
            print(f"  改名/改号（应为 0）: {renamed or '无'}")
            print(f"  基线之后新增: {unknown}")
        else:
            print("基线不存在")
        return 0

    payload = {
        "generated_at": __import__("datetime").date.today().isoformat(),
        "source": "src/api/db_setup.py",
        "note": ("已发布迁移的 版本号→名字 快照。规则：已在此快照中的版本号不得改名/改号；"
                 "新迁移号必须大于 max_version。刷新需在发布评审时执行并单独提交。"),
        "max_version": max(versions),
        "versions": versions,
    }
    BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"已写入 {BASELINE}（{len(versions)} 条，max={max(versions)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
