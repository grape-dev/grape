import inspect
import json
import os
import re
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
for _p in (ROOT, os.path.join(ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

SYSTEMD_SCRIPT = os.path.join(ROOT, "scripts", "grape-systemd-run.sh")
DOMAINS = ("mgmt", "runtime", "insight")

WRITE_DDL = [
    re.compile(r'_ensure_column\(\s*\w+\s*,\s*"([a-z0-9_]+)"'),
    re.compile(r'_owned_skip\(\s*"([a-z0-9_]+)"'),
    re.compile(r"ALTER TABLE\s+`?([a-z0-9_]+)`?"),
    re.compile(r"CREATE TABLE IF NOT EXISTS\s+`?([a-z0-9_]+)`?"),
]
PROBE_MARKERS = ("_base_table_present(", "_table_present(", "information_schema",
                 "PRAGMA table_info", "IF NOT EXISTS")

EXCEPTIONS = {
    "202611060002": ("V1,V3,V4",
                     "branch_guard_state 由 runtime/schema_ddl.py 建表（owner=runtime），"
                     "本迁移却缺省注册在 mgmt 且 _ensure_column 未开 raise_on_guard —— "
                     "与 F3 同族；整族收敛要连同 takeover 系列一起在三库环境验证"),
    "202611170001": ("V1", "takeover_sessions 同族：声明 mgmt，属主 runtime（列增删分在 0002~0004）"),
    "202611170002": ("V1,V3,V4", "takeover_client_session 列：缺省 mgmt + 未开 raise_on_guard"),
    "202611170003": ("V1,V3,V4", "finish_request 列：缺省 mgmt + 未开 raise_on_guard"),
    "202611170004": ("V1,V3,V4", "result_json 列：缺省 mgmt + 未开 raise_on_guard"),
    "202611170030": ("V1", "平台对象表 owner=insight，声明 mgmt；建表走 CREATE ... IF NOT EXISTS 幂等"),
    "202611170036": ("V1", "grape_t_repo_credentials owner=insight，列放宽幂等"),
    "202611200001": ("V1",
                     "takeover_sessions.user_id 放宽：故意跨库（uses_own_dsn + transaction('runtime')），"
                     "先探 information_schema.columns 再改，缺表即 no-op"),
}


def _processes() -> dict:
    script = open(SYSTEMD_SCRIPT, encoding="utf-8").read()
    modules = dict(re.findall(
        r"^\s+(mgmt|event|worker|insight)\)\s+module=\"([^\"]+)\"", script, re.M))
    dbs: dict = {}
    for roles, name in re.findall(r"^\s+([a-z|]+)\)\s*_db_name=\"([^\"]+)\"", script, re.M):
        for r in roles.split("|"):
            dbs[r] = name
    owners: dict = {}
    for roles, owner in re.findall(
            r"^\s+([a-z|]+)\)\s+export GRAPE_MIGRATION_OWNER=\"([^\"]*)\"", script, re.M):
        for r in roles.split("|"):
            owners[r] = owner

    def _domain(db_name: str) -> str:
        for d in DOMAINS:
            if db_name == f"grape_{d}_db":
                return d
        return ""

    out = {}
    for role in ("mgmt", "event", "worker", "insight"):
        db = dbs.get(role, "")
        out[role] = {"module": modules.get(role, ""), "db": db,
                     "domain": _domain(db), "migration_owner": owners.get(role, "")}
    return out


def _ownership() -> dict:
    with open(os.path.join(ROOT, "configs", "table_ownership.json"), encoding="utf-8") as f:
        return json.load(f)["tables"]


def _write_ddl_tables(fn_src: str, ownership: dict) -> set:
    return {t for pat in WRITE_DDL for t in pat.findall(fn_src) if t in ownership}


def _violations() -> dict:
    from src.api import db_setup

    ownership = _ownership()
    migrators = {p["migration_owner"] for p in _processes().values() if p["migration_owner"]}
    out = {}
    for m in db_setup._MIGRATIONS:
        if not m.fn:
            continue
        try:
            src = inspect.getsource(m.fn)
        except Exception:
            continue
        tables = _write_ddl_tables(src, ownership)
        if not tables:
            continue
        owners = {ownership[t] for t in tables}
        declared = set(m.domains or ("mgmt",))
        executable = {d for d in migrators if d in declared}
        found = set()
        for o in owners:
            if o != "mgmt" and o not in declared:
                found.add("V1")
            if o not in migrators:
                found.add("V2")
        non_owner_exec = {d for d in executable if d not in owners}
        if non_owner_exec and not any(k in src for k in PROBE_MARKERS):
            found.add("V3")
        if non_owner_exec and "_ensure_column(" in src and "raise_on_guard=True" not in src:
            found.add("V4")
        if found:
            out[m.version] = (m.name, sorted(found), sorted(declared), sorted(owners),
                              sorted(executable))
    return out


def test_process_map_matches_four_process_topology():
    procs = _processes()
    assert set(procs) == {"mgmt", "event", "worker", "insight"}
    for role, p in procs.items():
        assert p["module"].startswith("src.api.grape_"), f"{role} 缺模块映射"
        assert p["domain"], f"{role} 的库名推不出域（{p['db']}）"

    assert procs["mgmt"]["domain"] == "mgmt"
    assert procs["event"]["domain"] == procs["worker"]["domain"] == "runtime", "event/worker 必须共库"
    assert procs["insight"]["domain"] == "insight"

    migrator_by_domain: dict = {}
    for role, p in procs.items():
        if p["migration_owner"]:
            assert p["migration_owner"] == p["domain"], (
                f"{role} 以 {p['migration_owner']} 的迁移身份跑在 {p['domain']} 库上")
            migrator_by_domain.setdefault(p["domain"], []).append(role)
    assert migrator_by_domain == {"mgmt": ["mgmt"], "runtime": ["event"], "insight": ["insight"]}, (
        f"每个域只能有一个迁移执行者，实际 {migrator_by_domain}")
    assert procs["worker"]["migration_owner"] == "", (
        "worker 不得导出 GRAPE_MIGRATION_OWNER：它与 event 共库，重复下发同一 DDL 会并发冲突")


def test_no_new_migration_violates_the_process_domain_contract():
    bad = _violations()
    unexpected = {v for v in bad if v not in EXCEPTIONS
                  or tuple(bad[v][1]) != tuple(EXCEPTIONS[v][0].split(","))}
    stale = [v for v in EXCEPTIONS if v not in bad]
    assert not unexpected, (
        "迁移执行域与 4 进程拓扑不符（会「台账有、列没有」或对缺表空转）：\n"
        + "\n".join(f"  {v} {bad[v][0]}: {bad[v][1]} declared={bad[v][2]} "
                    f"owners={bad[v][3]} exec={bad[v][4]}"
                    for v in sorted(unexpected))
        + "\n（确属存量且已定性，就登记进 EXCEPTIONS，写清类别与原因）"
    )
    assert not stale, f"EXCEPTIONS 里这些已不再违规，请删掉对应行: {stale}"


def test_default_domain_asymmetry_is_the_known_trap():
    from src.api import db_setup

    assert "m.domains or ()" in inspect.getsource(db_setup.run_domain_migrations), (
        "run_domain_migrations 的缺省应是「谁都不跑」；若改成 or ('mgmt',)，本守卫的 V1 判据要同步")
    mgmt_only = next(m for m in db_setup._MIGRATIONS if tuple(m.domains) == ("mgmt",) and m.fn)
    assert db_setup._migration_domain_allows(mgmt_only, "mgmt") is True, "缺省域只在 mgmt 跑"
    assert db_setup._migration_domain_allows(mgmt_only, "runtime") is False, (
        "缺省 mgmt 的迁移不得在 runtime 域执行（run_domain_migrations 用 m.domains or ()）")
    runtime_only = next(m for m in db_setup._MIGRATIONS if m.version == "202611183010")
    assert db_setup._migration_domain_allows(runtime_only, "mgmt") is False, "显式 runtime 不应在 mgmt 跑"


def test_issue_org_snapshot_migration_runs_in_the_owner_domain():
    from src.api import db_setup

    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202611183010")
    assert mig.domains == ("runtime",), f"202611183010 注册域应为 ('runtime',)，实际 {mig.domains}"
    assert "raise_on_guard=True" in inspect.getsource(mig.fn)


def test_org_table_rename_migration_skips_tables_missing_in_this_domain():
    from src.api import db_setup

    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202611191000")
    assert set(mig.domains) == {"mgmt", "runtime"}
    assert "_base_table_present(" in inspect.getsource(mig.fn)
    assert "return True" in inspect.getsource(db_setup._base_table_present), "探针失败必须 fail-safe"


def test_base_table_present_probe_on_sqlite():
    import sqlite3

    from src.api.db_setup import _base_table_present

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t_demo (id INTEGER)")
    c = conn.cursor()
    assert _base_table_present(c, "t_demo") is True
    assert _base_table_present(c, "t_missing") is False

    class _Boom:
        def execute(self, *a, **kw):
            raise RuntimeError("probe exploded")

    assert _base_table_present(_Boom(), "whatever") is True


def test_issue_snapshot_migration_fails_loudly_when_run_outside_owner_domain(monkeypatch):
    from src.api import db_setup
    from src.kernel import table_ownership

    monkeypatch.setattr(table_ownership, "foreign_owner",
                        lambda tbl: "runtime" if tbl == "issue" else "")
    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202611183010")
    with pytest.raises(RuntimeError):
        mig.fn()


def test_issue_snapshot_migration_is_silent_for_the_owner_domain(monkeypatch):
    from src.api import db_setup
    from src.kernel import table_ownership

    monkeypatch.setattr(table_ownership, "foreign_owner", lambda tbl: "")
    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202611183010")
    mig.fn()
