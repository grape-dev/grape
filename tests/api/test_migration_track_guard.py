import ast
import collections
import pathlib
import re

DB_SETUP = pathlib.Path(__file__).resolve().parents[2] / "src" / "api" / "db_setup.py"
REPO_ROOT = DB_SETUP.parents[2]
LEGACY_CALL_PREFIXES = ("_migrate_", "_mig_", "_ensure_")


def _tree():
    return ast.parse(DB_SETUP.read_text(encoding="utf-8"))


def _legacy_track_calls() -> set:
    fn = next(n for n in _tree().body
              if isinstance(n, ast.FunctionDef) and n.name == "_run_all_migrations")
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            nm = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if nm and nm.startswith(LEGACY_CALL_PREFIXES):
                names.add(nm)
    return names


def _module_str_consts(tree) -> dict:
    consts = {}
    for n in tree.body:
        if (isinstance(n, ast.Assign) and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str)):
            consts[n.targets[0].id] = n.value.value
    return consts


def _resolve_static_str(node, consts):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _registered_versions() -> list:
    tree = _tree()
    consts = _module_str_consts(tree)
    spreads = _spread_imports(tree)
    versions = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if (getattr(fn, "id", None) or getattr(fn, "attr", None)) != "register_migration":
            continue
        if node.args:
            versions.append(_resolve_static_str(node.args[0], consts))
            continue
        for kw in node.keywords:
            if kw.arg == "version":
                versions.append(_resolve_static_str(kw.value, consts))
            elif kw.arg is None:
                versions.append(_resolve_spread_version(kw.value, spreads))
    return versions


def _spread_imports(tree) -> dict:
    out = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ImportFrom) and node.module):
            continue
        for alias in node.names:
            if alias.asname and alias.name.startswith("MIGRATION"):
                out[alias.asname] = (node.module, alias.name)
    return out


def _dict_assign_versions(tree, dict_name: str) -> list:
    consts = _module_str_consts(tree)
    out = []
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == dict_name
                and isinstance(node.value, ast.Dict)):
            continue
        version = None
        for key, value in zip(node.value.keys, node.value.values):
            if isinstance(key, ast.Constant) and key.value == "version":
                version = _resolve_static_str(value, consts)
                break
        out.append(version)
    return out


def _dict_version(module: str, dict_name: str):
    path = REPO_ROOT.joinpath(*module.split(".")).with_suffix(".py")
    if not path.exists():
        return None
    versions = _dict_assign_versions(ast.parse(path.read_text(encoding="utf-8")),
                                     dict_name)
    return versions[0] if versions else None


def _resolve_spread_version(node, spreads: dict):
    if not isinstance(node, ast.Name):
        return None
    target = spreads.get(node.id)
    if not target:
        return None
    module, dict_name = target
    return _dict_version(module, dict_name)


DOMAIN_MIGRATION_DIRS = ("runtime", "mgmt", "insight")


def _domain_migration_dicts() -> dict:
    out = {}
    for domain in DOMAIN_MIGRATION_DIRS:
        mig_dir = REPO_ROOT / "src" / "domains" / domain / "migrations"
        for path in sorted(mig_dir.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for version in _dict_assign_versions(tree, "MIGRATION"):
                out[f"{domain}/{path.name}"] = version
    return out


def test_legacy_track_is_frozen():
    from src.api.db_setup import LEGACY_TRACK_FROZEN

    actual = _legacy_track_calls()
    frozen = set(LEGACY_TRACK_FROZEN)
    added = actual - frozen
    removed = frozen - actual
    assert not added, (
        f"老轨 _run_all_migrations() 新增了迁移调用: {sorted(added)}。\n"
        "存量库启动只跑注册式迁移，写在这里的补列/补表永远不会执行（线上表现为 "
        "Unknown column 1054 + 接口静默返回空）。请改成 register_migration(...) 注册式迁移。"
    )
    assert not removed, (
        f"老轨 _run_all_migrations() 少了迁移调用: {sorted(removed)}。\n"
        "若确为有意删除（迁移已改注册式），请同步更新 LEGACY_TRACK_FROZEN 常量。"
    )


LEGACY_INDEX_DDL_FROZEN = frozenset({
    "idx_agent_runtimes_engine_uid",
    "idx_agent_sessions_repo",
    "idx_agent_tasks_engine_uid",
    "idx_agent_tasks_event",
    "idx_agent_tasks_issue_session",
    "idx_agent_tasks_repo_status",
    "idx_agent_tasks_runtime",
    "idx_agent_tasks_runtime_status",
    "idx_agent_tasks_session",
    "idx_agent_tasks_status",
    "idx_agent_type_runtime_pool_engine_uid",
    "idx_autopilot_exec_status",
    "idx_autopilot_exec_task",
    "idx_autopilot_tasks_enabled",
    "idx_autopilot_tasks_repo",
    "idx_bot_seen_messages_app_id",
    "idx_bot_seen_messages_seen_at",
    "idx_chat_conv_repo_issue",
    "idx_chat_conv_status",
    "idx_engine_capabilities_engine_uid",
    "idx_event_route_config_repo",
    "idx_events_issue_id",
    "idx_events_repo_issue",
    "idx_events_repo_key",
    "idx_events_status",
    "idx_issue_agent_session_repo",
    "idx_kwq_dim_created",
    "idx_kwq_source_seq",
    "idx_kwq_status_retry",
    "idx_latency_log_created",
    "idx_latency_log_duration",
    "idx_latency_log_path",
    "idx_latency_log_source",
    "idx_market_scene_id",
    "idx_runtime_credentials_credential_uid",
    "idx_scene_market_category_id",
    "idx_scene_market_is_featured",
    "idx_scene_market_repo_key",
    "idx_scene_market_scope",
    "idx_scene_market_source",
    "idx_scene_skill_ref_skill_name",
    "idx_skill_category_id",
    "idx_skill_is_featured",
    "idx_task_messages_engine_uid",
    "idx_task_messages_task",
    "idx_tasks_repo_issue",
    "idx_tasks_user_status",
    "idx_uploaded_files_ref",
    "idx_uploaded_files_scope",
})

_INDEX_DDL_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_]\w*)", re.I)


def _legacy_index_names() -> set:
    fn = next(n for n in _tree().body
              if isinstance(n, ast.FunctionDef) and n.name == "_create_indexes")
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            m = _INDEX_DDL_RE.match(node.value)
            if m:
                names.add(m.group(1))
    return names


def test_legacy_index_ddl_is_frozen():
    actual = _legacy_index_names()
    frozen = set(LEGACY_INDEX_DDL_FROZEN)
    added = actual - frozen
    removed = frozen - actual
    assert not added, (
        f"老轨 _create_indexes() 新增了索引: {sorted(added)}。\n"
        "存量库启动只跑注册式迁移，写在这里的补索引永远不会执行（查询仍全表扫）。"
        "请改成 register_migration(...)，不要把名字加进 LEGACY_INDEX_DDL_FROZEN。"
    )
    assert not removed, (
        f"老轨 _create_indexes() 少了索引: {sorted(removed)}。\n"
        "若确为有意删除（索引改注册式/被组合索引取代），请同步更新 "
        "LEGACY_INDEX_DDL_FROZEN 常量。"
    )


def test_registered_versions_unique():
    versions = _registered_versions()
    dup = {v: c for v, c in collections.Counter(versions).items() if c > 1}
    assert not dup, (
        f"注册式迁移版本号撞号: {dup}。同号迁移会被判「已执行」永久跳过，"
        "请改用未占用的号（日期+序号顺延）。"
    )


def test_registered_versions_unique_at_runtime():
    from src.api import db_setup as ds

    versions = [m.version for m in ds._MIGRATIONS]
    dup = {v: c for v, c in collections.Counter(versions).items() if c > 1}
    names = {v: [m.name for m in ds._MIGRATIONS if m.version == v] for v in dup}
    assert not dup, (
        f"运行时注册表撞号: {names}。版本台账以 version 为键，同号后登记者"
        "会被判「已执行」永久跳过（payload-guard 这类无 post_check 的更是静默跳过），"
        "请 renumber 到未占用号（日期+序号顺延）。"
    )


def test_domain_migration_dicts_unique_and_registered():
    from src.api import db_setup as ds

    dicts = _domain_migration_dicts()
    assert dicts, "未解析到任何域迁移 MIGRATION 字典"
    unresolved = [k for k, v in dicts.items() if not v]
    assert not unresolved, f"域迁移 MIGRATION 字典 version 解析失败: {unresolved}"
    dup = {
        v: sorted(k for k, vv in dicts.items() if vv == v)
        for v, c in collections.Counter(dicts.values()).items() if c > 1
    }
    assert not dup, f"域迁移 MIGRATION 字典版本号撞号: {dup}"
    registered = {m.version for m in ds._MIGRATIONS}
    missing = sorted(set(dicts.values()) - registered)
    assert not missing, f"域迁移 MIGRATION 字典版本未进入注册表: {missing}"


def test_collision_renumber_20261224_pinned():
    from src.api import db_setup as ds
    from src.domains.runtime.migrations.runtime_credential_max_concurrent import (
        MIGRATION as _RT_MAX_CONCURRENT,
    )

    by_version = {}
    for m in ds._MIGRATIONS:
        by_version.setdefault(m.version, []).append(m.name)
    expected = {
        "202612210003": ["issue7074-review-pass-record-column"],
        "202612210004": ["issue7146-session-tmpdir-metrics-columns"],
        "202612240001": ["issue7716-grape-context-target-base-branch"],
        "202612240002": ["issue6708-opencode-probe-metrics-columns"],
        "202612240010": ["issue7401-fill-org-scene-template-nodes"],
        "202612240011": ["issue6734-runtime-credential-max-concurrent"],
        "202612240012": ["credential-circuit-window-columns"],
        "202612240013": ["issue4133-comment-dispatch-ledger-table"],
    }
    for version, names in expected.items():
        assert by_version.get(version) == names, (version, by_version.get(version))
    assert _RT_MAX_CONCURRENT["version"] == "202612240011"
    assert _RT_MAX_CONCURRENT["name"] == "issue6734-runtime-credential-max-concurrent"
    dup = {v: n for v, n in by_version.items() if len(n) > 1}
    assert not dup, f"注册表内仍存在撞号: {dup}"


def test_registered_versions_format():
    bad = [v for v in _registered_versions() if not (isinstance(v, str) and len(v) == 12 and v.isdigit())]
    assert not bad, f"迁移版本号格式不规范（应为 12 位数字）: {bad}"


def test_org_domain_text_migration_registered_for_both_domains():
    found = []
    for node in ast.walk(_tree()):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if (getattr(fn, "id", None) or getattr(fn, "attr", None)) != "register_migration":
            continue
        kws = {kw.arg: kw.value for kw in node.keywords}
        nm = kws.get("name")
        if not (isinstance(nm, ast.Constant) and nm.value == "d105-org-domain-text-normalize"):
            continue
        doms = kws.get("domains")
        elts = getattr(doms, "elts", [])
        found.append([e.value for e in elts if isinstance(e, ast.Constant)])

    assert found, ("d105-org-domain-text-normalize 未注册：存量 MySQL 库的 org_id "
                   "将保持 INT，新建 runtime 凭据报 1366")
    assert len(found) == 1, f"同名迁移重复登记: {found}"
    assert {"mgmt", "runtime"} <= set(found[0]), (
        f"登记域不全: {found[0]}——缺哪个域，那个库的 org_id 就不会被转换")

def test_create_table_migration_must_carry_post_check(monkeypatch):
    import sqlite3

    import pytest

    from src.api import db_setup as ds

    migs = [m for m in ds._MIGRATIONS
            if m.name == "create-autopilot-payload-guard-table"]
    assert len(migs) == 1, f"迁移未唯一注册: {[m.version for m in migs]}"
    mig = migs[0]
    assert callable(mig.post_check), "建表迁移缺 post_check：目标缺失会被静默盖章"

    monkeypatch.setattr(ds, "_owned_skip", lambda table, what="": False)
    monkeypatch.setattr(ds, "_migration_conn",
                        lambda domain, default=None: sqlite3.connect(":memory:"))
    monkeypatch.setattr(ds, "_table_present", lambda c, table: False)
    with pytest.raises(RuntimeError) as ei:
        mig.post_check()
    assert "grape_t_autopilot_payload_guard" in str(ei.value)

    monkeypatch.setattr(ds, "_table_present", lambda c, table: True)
    mig.post_check()


def test_failed_migration_fn_is_not_stamped(monkeypatch):
    import sqlite3

    from src.api import db_setup as ds

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp',"
        "'2026-10-30 00:00:00')")
    conn.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(ds, "_owned_skip", lambda table, what="": False)
    monkeypatch.setattr(ds, "filter_migration_registry", lambda registry: list(registry))

    calls = []

    def _boom():
        calls.append(1)
        raise RuntimeError("boom")

    mig = ds.Migration(version="209901010001", name="boom",
                       kind="safe", fn=_boom, domains=("mgmt",))
    ds._run_migrations_with_conn(conn, registry=[mig], allow_legacy=False)

    assert calls == [1], "迁移 fn 未被执行"
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        ("209901010001",)).fetchone()[0] == 0, \
        "fn 抛错却盖章 = 版本号盖死、永不重试"
    conn.close()
