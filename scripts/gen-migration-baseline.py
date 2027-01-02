#!/usr/bin/env python3
"""迁移版本号基线快照的生成与校验。

三种模式：

  无参数      只读体检：打印注册表与基线的差异
  --check     校验：撞号或「已发布迁移被改名/改号」返回 1，基线落后返回 2
  --write     重新切快照（发布评审时执行）

`--write` 在撞号或改名时**拒绝写盘**（返回 3）。这个脚本记的是「已发布的
版本号 → 名字」这一事实，不能拿来把门禁抓到的问题洗白。
"""
import argparse
import datetime
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
BASELINE = REPO / "tests" / "arch" / "migration_versions_baseline.json"

EXIT_OK = 0
EXIT_COLLISION_OR_RENAME = 1
EXIT_STALE = 2
EXIT_REFUSED_WRITE = 3


def load_registry():
    sys.path.insert(0, str(REPO))
    import src.api.db_setup as db_setup

    return [(m.version, m.name) for m in db_setup._MIGRATIONS]


def find_duplicates(pairs):
    """版本号 → 占用它的迁移名列表（只保留真正撞号的）。"""
    by_version = {}
    for version, name in pairs:
        by_version.setdefault(version, []).append(name)
    return {v: names for v, names in by_version.items() if len(names) > 1}


def load_baseline():
    if not BASELINE.exists():
        return None
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def report(dups, renamed, unknown, baseline):
    """打印三项体检结果；返回是否「真问题」（撞号/改名）。"""
    ok = True
    if dups:
        ok = False
        print(f"撞号（{len(dups)} 个版本号被多条迁移占用）：")
        for version, names in sorted(dups.items()):
            print(f"  {version}: " + " / ".join(names))
        print("  → 台账按版本号盖章，先跑的那条盖完章，另一条在任何环境都会被判"
              "「已执行」而永久跳过，它建的表/补的列永远不会出现。")
    else:
        print("撞号：无")

    if renamed:
        ok = False
        print(f"已发布迁移被改名/改号（{len(renamed)} 条）：")
        for version, (old, new) in sorted(renamed.items()):
            print(f"  {version}: 基线={old!r} 现在={new!r}")
        print("  → 库里按版本号判「已执行」，改名后对应 DDL 永远不会再跑。")
    else:
        print("改名/改号：无")

    if not unknown:
        print("基线之后新增：无")
    elif not baseline:
        print("基线不存在；首次引入请执行 --write 并提交。")
    else:
        print(f"WARN 基线落后 {len(unknown)} 条（max_version={baseline.get('max_version')}，"
              f"注册表最大={max(unknown)}）")
        print(f"     这 {len(unknown)} 条不在快照的 versions 里，改名/改号不会被上面的"
              "检查发现；发布评审时用 --write 重切。")
        shown = ", ".join(sorted(unknown)[:10])
        print("     新增号：" + shown + ("…" if len(unknown) > 10 else ""))

    return ok


def _diff(pairs):
    baseline = load_baseline()
    released = (baseline or {}).get("versions") or {}
    current = {v: n for v, n in pairs}
    renamed = {v: (released[v], current[v]) for v in released
               if v in current and current[v] != released[v]}
    unknown = [v for v in current if v not in released]
    return baseline, released, current, renamed, unknown


def check():
    pairs = load_registry()
    if not pairs:
        print("迁移注册表为空，检查 src/api/db_setup.py 的 _MIGRATIONS")
        return EXIT_COLLISION_OR_RENAME

    dups = find_duplicates(pairs)
    baseline, released, current, renamed, unknown = _diff(pairs)

    print(f"注册表 {len(pairs)} 条 / 唯一版本号 {len(current)} 条")
    if baseline:
        print(f"基线 {len(released)} 条 / max_version {baseline.get('max_version')}")

    if not report(dups, renamed, unknown, baseline):
        return EXIT_COLLISION_OR_RENAME
    if unknown:
        # 快照落后不代表代码写错，但会让这批迁移失去改名保护，所以仍返回非 0，
        # 由调用方决定是阻断还是只告警。
        return EXIT_STALE
    return EXIT_OK


def write():
    pairs = load_registry()
    dups = find_duplicates(pairs)
    if dups:
        print("拒绝刷新基线：注册表存在 %d 个撞号版本号。" % len(dups))
        for version, names in sorted(dups.items()):
            print(f"  {version}: " + " / ".join(names))
        print()
        print("原因：快照是「版本号 → 名字」的单值映射，撞号时排序靠后的那条会覆盖前一条，"
              "被覆盖的迁移直接从已发布快照里静默消失。此后再按正确方式给它改号，"
              "基线记的仍是另一条的名字，改名检查会反过来把修复判成回归。")
        print("→ 先在代码里把**尚未发布**的那条改成未占用号，再重新执行本命令。")
        return EXIT_REFUSED_WRITE

    baseline, released, current, renamed, _unknown = _diff(pairs)
    if renamed:
        print("拒绝刷新基线：%d 条已发布迁移被改名/改号。" % len(renamed))
        for version, (old, new) in sorted(renamed.items()):
            print(f"  {version}: 基线={old!r} 现在={new!r}")
        print()
        print("原因：重切快照会把改名后的名字当成「已发布」，等于用一条命令绕过 "
              "tests/arch/test_migration_version_integrity.py 的改名检查；而各环境库里"
              "那张已盖章的表不会跟着改，对应 DDL 永远不再执行。")
        print("→ 把名字改回去，或另起新号段新增一条迁移。")
        return EXIT_REFUSED_WRITE

    payload = {
        "generated_at": datetime.date.today().isoformat(),
        "source": "src/api/db_setup.py",
        "note": ("已发布迁移的 版本号→名字 快照。规则：已在此快照中的版本号不得改名/改号；"
                 "新迁移号必须大于 max_version。刷新需在发布评审时执行并单独提交；"
                 "存在撞号或改名时脚本会拒绝写盘。"),
        "max_version": max(current),
        "versions": current,
    }
    BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    print(f"已写入 {BASELINE}")
    print(f"  条目 {len(current)} 条（较上次 +{len(current) - len(released)}），"
          f"max_version={max(current)}")
    return EXIT_OK


def main():
    ap = argparse.ArgumentParser(description="迁移版本号基线快照的生成与校验")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="校验撞号与改名；基线落后也返回非 0")
    mode.add_argument("--write", action="store_true",
                      help="重新切快照（仅发布评审；撞号或改名时拒绝写盘）")
    args = ap.parse_args()

    if args.write:
        return write()
    if args.check:
        return check()

    pairs = load_registry()
    if not pairs:
        print("迁移注册表为空，检查 src/api/db_setup.py 的 _MIGRATIONS")
        return EXIT_COLLISION_OR_RENAME
    dups = find_duplicates(pairs)
    baseline, _released, current, renamed, unknown = _diff(pairs)
    print(f"注册表: {len(pairs)} 条，唯一版本号: {len(current)}")
    report(dups, renamed, unknown, baseline)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
