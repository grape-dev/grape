from __future__ import annotations

import json
import logging
import pathlib

import pytest

from src.kernel import db_registry, table_ownership

_MANIFEST = pathlib.Path(__file__).resolve().parents[2] / "configs" / "table_ownership.json"


def _manifest() -> dict:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))


def _fake_conn(missing: set[str]):
    class _Cur:
        def __init__(self) -> None:
            self.table = ""

        def execute(self, sql, params=None):
            self.table = str((params or ("", ""))[1]).strip().lower() if params else ""
            return self

        def fetchone(self):
            return None if self.table in missing else ("yes",)

        def close(self):
            pass

    class _Conn:
        def __init__(self) -> None:
            self.cur = _Cur()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    return _Conn()


@pytest.fixture()
def insight_only(monkeypatch):
    monkeypatch.setenv("GRAPE_DSN_INSIGHT", "mysql://u:***@db-host:3307/grape_test_insight")
    for k in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "insight")
    monkeypatch.setenv("GRAPE_DSN_MGMT", "mysql://u:***@db-host:3307/grape_test_mgmt")
    monkeypatch.setenv("GRAPE_DSN_RUNTIME", "mysql://u:***@db-host:3307/grape_test_runtime")
    table_ownership.reload_manifest()
    yield
    table_ownership.reload_manifest()


def test_exempt_names_keep_their_ownership_but_leave_the_sample():
    m = _manifest()
    for name in ("grape_t_guard_check", "grape_t_guard_finding"):
        assert m["tables"].get(name) == "insight", f"{name} 的归属不能丢（否则跨域守卫静默）"
        assert name in set(m["_residency_sample_exclude"]["tables"])


def test_owner_of_still_answers_for_exempt_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_DDL_OWNER_GUARD", "1")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    assert table_ownership.owner_of("grape_t_guard_check") == "insight"
    assert table_ownership.owner_of("grape_t_guard_finding") == "insight"
    assert table_ownership.foreign_owner("grape_t_guard_check", "mgmt") == "insight"
    assert table_ownership.owner_of("grape_t_guard_check") == "insight"


def test_startup_sample_skips_exempt_tables(insight_only, monkeypatch):
    missing = {"grape_t_guard_check", "grape_t_guard_finding"}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert not any("grape_t_guard_" in p for p in problems), problems


def test_startup_sample_still_flags_a_real_missing_table(insight_only, monkeypatch):
    missing = {f"{t}" for t in ("grape_t_merge_gate_log",)}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert any("grape_t_merge_gate_log" in p for p in problems), problems


def test_critical_sample_table_cannot_be_exempted_by_mistake(monkeypatch, tmp_path):
    import json as _json
    import shutil

    manifest = _json.loads(_MANIFEST.read_text(encoding="utf-8"))
    manifest["_residency_sample_exclude"]["tables"] = (list(manifest["_residency_sample_exclude"]["tables"])
                                                      + ["external_identities"])
    target = tmp_path / "table_ownership.json"
    target.write_text(_json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(table_ownership, "_MANIFEST", target)
    monkeypatch.setenv("GRAPE_DSN_MGMT", "mysql://u:***@db-host:3307/grape_test_mgmt")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
    table_ownership.reload_manifest()
    try:
        assert "external_identities" in table_ownership.residency_sample_excluded()
        monkeypatch.setattr(db_registry, "new_connection",
                            lambda dom, autocommit=True: _fake_conn({"external_identities"}))
        problems = db_registry.warn_domain_table_residency("mgmt")
        assert any("external_identities" in p for p in problems), (
            "关键表被写进豁免名单后仍必须被抽样并告警，否则 1146 实锤探针会静默失效")
    finally:
        table_ownership.reload_manifest()
        shutil.copyfile(_MANIFEST, target) if False else None


@pytest.fixture()
def three_dbs(monkeypatch):
    """三库拓扑（三个 DSN 都在）：自检会逐域抽样，告警去重是进程级状态，用例前后清空。"""
    for dom in ("MGMT", "RUNTIME", "INSIGHT"):
        monkeypatch.setenv(f"GRAPE_DSN_{dom}", f"mysql://u:***@db-host:3307/grape_test_{dom.lower()}")  # secrets-check: allow (dummy DSN, placeholder password)
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "event")
    table_ownership.reload_manifest()
    db_registry.reset_residency_warnings()
    yield
    db_registry.reset_residency_warnings()
    table_ownership.reload_manifest()


def test_admin_ai_tables_keep_their_ownership_but_leave_the_sample():
    """#7250 的 admin 两表：表结构在独立仓，本仓补建只会复制 schema → 保留归属、退出抽样。"""
    m = _manifest()
    for name in ("admin_ai_chat_message", "admin_agent_alert"):
        assert m["tables"].get(name) == "mgmt", f"{name} 的归属不能丢（否则跨域守卫静默）"
        assert name in set(m["_residency_sample_exclude"]["tables"])
        assert name in m["_provenance"]["tables"], "豁免必须有外部写入方取证，否则等于静音探针"


def test_admin_external_family_all_exempted_with_provenance():
    """QA 复审轮：admin 同源家族（独立仓 grape-admin 建表、归属库缺席）逐张登记豁免 + provenance。

    只豁免 AI 两表会让 mgmt 抽样前 3 变成 admin_ai_chat_session / admin_ai_history ——
    告警换名复现且被判成「本仓迁移缺失」（处置方向相反）。家族豁免后抽样前 3 不再含 admin 家族缺席表。
    """
    m = _manifest()
    family = ("admin_ai_chat_session", "admin_ai_history", "admin_ai_template",
              "admin_audit_log", "admin_users", "admin_roles",
              "admin_permission_menus", "admin_role_menu_rel")
    for name in family:
        assert m["tables"].get(name) == "mgmt", f"{name} 的归属不能丢"
        assert name in set(m["_residency_sample_exclude"]["tables"]), (
            f"{name} 未登记豁免：抽样轮到它会报无法消除的「不在 DSN 库」")
        assert name in m["_provenance"]["tables"], f"{name} 缺 provenance 取证"
    # admin_accounts 是家族里唯一的反例：本仓有 DDL 且归属库实存，不得被顺手豁免。
    assert "admin_accounts" not in set(m["_residency_sample_exclude"]["tables"])


def test_startup_sample_skips_admin_ai_tables(three_dbs, monkeypatch):
    """mgmt 域抽样不再对这两张表报「不在 DSN 库」（此前每次启动各 20 条）。"""
    missing = {"admin_ai_chat_message", "admin_agent_alert"}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("mgmt")
    assert not any("admin_ai_chat_message" in p or "admin_agent_alert" in p for p in problems), problems


def test_repeated_call_warns_once_but_returns_full_problems(three_dbs, monkeypatch, caplog):
    """同进程同域同表只 log 一次（四入口各调一次不该产生四份日志）；problems 仍返回全量。"""
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn({"grape_t_merge_gate_log"}))
    with caplog.at_level(logging.WARNING):
        first = db_registry.warn_domain_table_residency("insight")
        second = db_registry.warn_domain_table_residency("insight")
    hits = [r for r in caplog.records if "grape_t_merge_gate_log" in r.getMessage()]
    assert len(hits) == 1, [r.getMessage() for r in caplog.records]
    assert any("grape_t_merge_gate_log" in p for p in first), first
    assert any("grape_t_merge_gate_log" in p for p in second), "problems 必须保持全量，调用方口径不变"


def test_warning_text_no_longer_infers_from_provenance(three_dbs, monkeypatch, tmp_path):
    """QA Standards：告警文案不得从 `_provenance` 推断「外部写入方」。

    把 provenance 仍登记、但被剔除出豁免名单的表抽成缺席，文案必须走「迁移缺失 / 未登记豁免」
    双方向提示——不再因为 provenance 有键就指向豁免名单（语义过载的旧路径已删）。
    """
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert "grape_t_guard_check" in manifest["_provenance"]["tables"]  # 前置：provenance 仍登记
    manifest["_residency_sample_exclude"]["tables"] = [
        t for t in manifest["_residency_sample_exclude"]["tables"] if t != "grape_t_guard_check"]
    target = tmp_path / "table_ownership.json"
    target.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(table_ownership, "_MANIFEST", target)
    table_ownership.reload_manifest()
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn({"grape_t_guard_check"}))
    problems = db_registry.warn_domain_table_residency("insight")
    hit = [p for p in problems if "grape_t_guard_check" in p]
    assert hit, problems
    assert "迁移缺失" in hit[0] and "_residency_sample_exclude" in hit[0], hit[0]
    assert "已登记 _residency_sample_exclude" not in hit[0], "provenance 有键不得推断出已豁免"


def test_warning_for_exempted_critical_table_claims_expected_absence(three_dbs, monkeypatch, tmp_path):
    """豁免名单内的表真被抽样到时（关键表强制探针不可豁免），文案要说「已登记豁免、缺席属预期」。"""
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    # external_identities 是关键表：即使误写入豁免名单，抽样仍强制包含它
    manifest["_residency_sample_exclude"]["tables"] = (
        list(manifest["_residency_sample_exclude"]["tables"]) + ["external_identities"])
    target = tmp_path / "table_ownership.json"
    target.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(table_ownership, "_MANIFEST", target)
    table_ownership.reload_manifest()
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn({"external_identities"}))
    problems = db_registry.warn_domain_table_residency("mgmt")
    hit = [p for p in problems if "external_identities" in p]
    assert hit and "已登记 _residency_sample_exclude" in hit[0], problems


def test_warning_points_unexempted_missing_tables_at_missing_migrations(three_dbs, monkeypatch):
    """没有登记豁免的真缺表，告警要指向本仓迁移缺失（并提示外部写入方的另一处置方向）。"""
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn({"grape_t_merge_gate_log"}))
    problems = db_registry.warn_domain_table_residency("insight")
    hit = [p for p in problems if "grape_t_merge_gate_log" in p]
    assert hit and "迁移缺失" in hit[0], problems


def test_dedup_key_separates_dsn_parse_from_connect_failure(three_dbs, monkeypatch, caplog):
    """同一域先 DSN 解析失败再连接失败：两类是不同对象，先出现不得静默掉后出现（QA Standards）。

    旧键 (dom, \"\") 让两类共用一个去重槽：解析失败先落键，连接失败的告警被吞。
    新键并入错误类型（dsn-parse-error / connect-error），两类各 log 一次。
    """
    calls = {"n": 0}

    def flaky_new_connection(dom, autocommit=True):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first: connect refused")
        return _fake_conn({"grape_t_merge_gate_log"})

    # 第一轮：连接失败 → 键 (dom, connect-error)
    monkeypatch.setattr(db_registry, "new_connection", flaky_new_connection)
    monkeypatch.setattr(db_registry, "parse_dsn",
                        lambda dsn: (_ for _ in ()).throw(ValueError("port bad")))
    with caplog.at_level(logging.WARNING):
        db_registry.warn_domain_table_residency("insight")
    assert any("DSN 解析失败" in r.getMessage() for r in caplog.records), (
        "DSN 解析失败必须先告警（键 dsn-parse-error）")

    # 第二轮：同一进程内 DSN 修好、改为连接失败 → 键 (dom, connect-error) 与解析失败不同槽，必须还能告警
    monkeypatch.setattr(db_registry, "parse_dsn", lambda dsn: {"database": "grape_test_insight"})
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        db_registry.warn_domain_table_residency("insight")
    assert any("连接失败" in r.getMessage() for r in caplog.records), (
        "解析失败与连接失败是不同对象：旧键 (dom, \"\") 会让后者被前者静默掉")
