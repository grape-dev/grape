"""迁移登记守卫：`src/**/migrations/*.py` 的 MIGRATION 必须被 `db_setup` 引用。

复现背景（PR #3656 / QA F2）：`user_attribution_pending` 的迁移模块留在树里，但合并
把 `db_setup.register_migration(...)` 登记丢了 —— 模块成死代码，新装库与升级库都不建表，
写路径 try/except 吞成 WARNING，端到端用例直接 `no such table`。既有守卫只查「同号异名」，
不查「登记缺失」，因此 8 passed 仍全绿。

纪律：新增迁移模块必须同时登记；确属历史遗留（已废弃且不入库）的模块进 LEGACY_ALLOWLIST 并写明原因。
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
DB_SETUP = ROOT / "src/api/db_setup.py"

#: 历史遗留：模块仍在树里但登记已撤（拆/弃用），不入库、不建表。
LEGACY_ALLOWLIST = {
    "src/domains/runtime/migrations/ensure_pr_review_dedupe_guard_table.py",  # 建表并入 schema_ddl
    "src/domains/runtime/migrations/sandbox_lifecycle_events_table.py",       # 同上
    "src/domains/mgmt/migrations/drop_same_domain_links.py",                  # 破坏性 DDL 已回滚
    "src/domains/mgmt/migrations/seed_platform_bot_from_file.py",             # 启动期 seed 取代
}


def _migrations():
    out = {}
    for p in (ROOT / "src").rglob("migrations/*.py"):
        t = p.read_text(encoding="utf-8")
        m = re.search(r'"version":\s*"([0-9]+)"', t)
        if not m:
            continue
        name = re.search(r'"name":\s*"([^"]+)"', t)
        out[str(p.relative_to(ROOT))] = (m.group(1), name.group(1) if name else "")
    return out


def test_post_check_logs_use_the_registered_version():
    """`post_check` 日志里的迁移号必须与登记的 `version` 一致。

    改号时最容易只改 `db_setup.register_migration` 一处，留下 post_check 日志里的旧号：
    线上按日志排障会认错迁移（本轮 Required 的同类问题）。模块注释里引用历史号属正常，
    因此只守 post_check 这层功能性字符串。
    """
    stale = []
    for rel, (ver, _name) in _migrations().items():
        src = (ROOT / rel).read_text(encoding="utf-8")
        for logged in set(re.findall(r"\b(20[0-9]{10})\s+post_check", src)):
            if logged != ver:
                stale.append(f"{rel}: registered {ver}, post_check logs {logged}")
    assert not stale, "\n".join(stale)


def test_every_migration_module_is_registered():
    src = DB_SETUP.read_text(encoding="utf-8")
    missing = []
    for rel, (ver, name) in _migrations().items():
        if rel in LEGACY_ALLOWLIST:
            continue
        if ver not in src and name not in src:
            missing.append(f"{rel} (version={ver}, name={name})")
    assert not missing, (
        "以下迁移模块未被 db_setup 登记（模块会成为死代码，表永远不建）：\n  "
        + "\n  ".join(missing)
        + "\n若确属历史遗留，加入 LEGACY_ALLOWLIST 并写明原因。")


def test_allowlist_entries_still_exist():
    """白名单只允许「模块仍在树里但不登记」，模块被删了就把条目删掉。"""
    paths = set(_migrations())
    stale = [p for p in LEGACY_ALLOWLIST if p not in paths]
    assert not stale, f"LEGACY_ALLOWLIST 有过期条目（模块已不存在）：{stale}"


def test_no_duplicate_version_with_different_name():
    """同号异名会让版本表判「已执行」而永久跳过后者（既有守卫只记 ERROR，不阻断）。"""
    src = DB_SETUP.read_text(encoding="utf-8")
    seen = {}
    clashes = []
    for ver, name in re.findall(r'version="([0-9]+)",\s*\n\s*name="([^"]+)"', src):
        if ver in seen and seen[ver] != name:
            clashes.append(f"{ver}: {seen[ver]} vs {name}")
        seen[ver] = name
    assert not clashes, f"db_setup 中同号异名迁移：{clashes}"
