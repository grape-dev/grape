import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import plugin_audit as pa

UID = 9955
REPO = "gitcode:org/pg-mine"
OTHER = "gitcode:org/pg-theirs"
MARK = "pg5516"
NOW = datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _user():
    return {"id": UID, "username": "u9955", "org_id": 0, "org_role": "owner"}


def _ingest(rows):
    return pa.ingest(rows)


def _seed_calls():
    _ingest([
        {"ts": _iso(NOW - timedelta(hours=2)), "plugin": MARK + "-a", "command": "health",
         "adapter": "http", "duration_ms": 120, "exit_code": 0, "outcome": "success",
         "runtime_id": 11, "task_id": "t_5516a", "repo_key": REPO, "error_json": ""},
        {"ts": _iso(NOW - timedelta(hours=1)), "plugin": MARK + "-a", "command": "run",
         "adapter": "http", "duration_ms": 900, "exit_code": 2, "outcome": "failed",
         "runtime_id": 11, "task_id": "t_5516b", "repo_key": REPO,
         "error_json": "boom token=grape_SECRETXYZ123456"},
        {"ts": _iso(NOW - timedelta(minutes=30)), "plugin": MARK + "-a", "command": "run",
         "adapter": "http", "duration_ms": 30000, "exit_code": 0, "outcome": "timeout",
         "runtime_id": 11, "task_id": "t_5516c", "repo_key": REPO, "error_json": ""},
        {"ts": _iso(NOW - timedelta(hours=3)), "plugin": MARK + "-b", "command": "health",
         "adapter": "cli", "duration_ms": 40, "exit_code": 0, "outcome": "success",
         "runtime_id": 12, "task_id": "t_5516d", "repo_key": REPO, "error_json": ""},
        {"ts": _iso(NOW - timedelta(hours=1)), "plugin": MARK + "-a", "command": "x",
         "adapter": "http", "duration_ms": 10, "exit_code": 0, "outcome": "success",
         "runtime_id": 11, "task_id": "", "repo_key": OTHER, "error_json": ""},
        {"ts": _iso(NOW - timedelta(hours=1)), "plugin": MARK + "-c", "command": "selftest",
         "adapter": "http", "duration_ms": 10, "exit_code": 0, "outcome": "success",
         "runtime_id": 11, "task_id": "", "repo_key": "", "error_json": ""},
    ])


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM grape_t_plugin_call_logs WHERE plugin LIKE ?", (MARK + "-%",))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
            c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?", (MARK + "-%",))
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (MARK + "%",))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (MARK + "%",))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()



def test_stats_buckets_on_returns_last_called_at_and_series():
    _grant(REPO)
    _seed_calls()
    res = pa.stats(_user(), range_hours=24, buckets=24)
    by_name = {p["plugin"]: p for p in res["plugins"]}
    a = by_name[MARK + "-a"]
    assert a["calls"] == 3 and a["failed"] == 2, "timeout 计失败（FAILED_OUTCOMES）"
    assert a["last_called_at"] == _iso(NOW - timedelta(minutes=30))
    series = a["series"]
    assert len(series) == 24, "24h 窗口 + buckets=24 → 24 个小时桶"
    assert sum(b["calls"] for b in series) == 3
    assert sum(b["failed"] for b in series) == 2
    for b in series:
        assert set(b) == {"bucket", "calls", "failed"}
        assert isinstance(b["bucket"], str) and "T" in b["bucket"]
    assert MARK + "-c" not in by_name
    assert res["total_calls"] == 4 and res["total_failed"] == 2


def test_stats_buckets_coarsen_to_requested_count():
    _grant(REPO)
    _seed_calls()
    res = pa.stats(_user(), range_hours=24, buckets=6)
    a = {p["plugin"]: p for p in res["plugins"]}[MARK + "-a"]
    assert 5 <= len(a["series"]) <= 7, "24h/buckets=6 → 约 6 个桶"
    assert sum(b["calls"] for b in a["series"]) == 3


def test_stats_daily_granularity_over_72h():
    _grant(REPO)
    _seed_calls()
    res = pa.stats(_user(), range_hours=240, buckets=240)
    a = {p["plugin"]: p for p in res["plugins"]}[MARK + "-a"]
    assert len(a["series"]) == 10, "240h → 10 个天桶"


def test_stats_default_shape_unchanged_no_series():
    _grant(REPO)
    _seed_calls()
    res = pa.stats(_user())
    assert set(res) == {"range_hours", "plugins", "total_calls", "total_failed"}
    for p in res["plugins"]:
        assert set(p) == {"plugin", "calls", "failed", "failure_rate", "avg_duration_ms"}
    a = {p["plugin"]: p for p in res["plugins"]}[MARK + "-a"]
    assert a["calls"] == 3 and a["failed"] == 2
    assert abs(a["failure_rate"] - round(2 / 3, 4)) < 1e-9
    assert a["avg_duration_ms"] == int((120 + 900 + 30000) / 3)


def test_stats_empty_scope_returns_empty_structure():
    res = pa.stats({"id": 875454, "username": "nobody", "org_id": 0}, buckets=24)
    assert res["plugins"] == [] and res["total_calls"] == 0 and res["total_failed"] == 0



def _client(user):
    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    app.dependency_overrides[require_org_member] = lambda: user
    app.dependency_overrides[require_admin] = lambda: user
    return TestClient(app)


def _drop_override():
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    app.dependency_overrides.pop(require_org_member, None)
    app.dependency_overrides.pop(require_admin, None)


def test_route_summary_empty_scope_returns_empty_not_5xx():
    cli = _client({"id": 875454, "username": "nobody", "org_id": 0})
    try:
        r = cli.get("/api/obs/plugin-calls/summary")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["plugins"] == [] and j["total_calls"] == 0 and j["total_failed"] == 0
    finally:
        _drop_override()


def test_route_summary_with_data_out_of_scope_404():
    _grant(REPO)
    _seed_calls()
    cli = _client(_user())
    try:
        r = cli.get("/api/obs/plugin-calls/summary")
        assert r.status_code == 200, r.text
        j = r.json()
        by_name = {p["plugin"]: p for p in j["plugins"]}
        a = by_name[MARK + "-a"]
        assert a["calls"] == 3 and a["failed"] == 2
        assert a["failure_rate"] == round(2 / 3, 4)
        assert a["last_called_at"]
        assert len(a["series"]) == 24, "默认 buckets=24 → 24 个小时桶"
        assert j["total_calls"] == 4 and j["total_failed"] == 2
        r = cli.get("/api/obs/plugin-calls/summary", params={"repo": "org/pg-theirs"})
        assert r.status_code == 404, r.text
        r = cli.get("/api/obs/plugin-calls/summary",
                    params={"repo": "org/pg-mine", "range_hours": 720, "buckets": 10})
        assert r.status_code == 200, r.text
        a2 = {p["plugin"]: p for p in r.json()["plugins"]}[MARK + "-a"]
        assert len(a2["series"]) == 10, "720h+buckets=10 → 10 个加粗桶"
    finally:
        _drop_override()


def test_route_detail_audit_fields_redaction_filters_pagination():
    _grant(REPO)
    _seed_calls()
    cli = _client(_user())
    try:
        r = cli.get("/api/obs/plugin-calls")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["total"] == 4, "他人仓库/机器级行不得进用户面"
        row = next(it for it in j["items"] if it["task_id"] == "t_5516b")
        for k in ("exit_code", "outcome", "task_id", "runtime_id", "repo_key", "error_json"):
            assert k in row, f"明细行缺审计字段 {k}"
        assert row["outcome"] == "failed" and row["exit_code"] == 2
        assert row["repo_key"] == REPO and row["runtime_id"] == 11
        assert "grape_SECRETXYZ123456" not in row["error_json"], "error_json 必须已脱敏"
        assert "***" in row["error_json"]
        r = cli.get("/api/obs/plugin-calls", params={"outcome": "success"})
        assert r.json()["total"] == 2
        r = cli.get("/api/obs/plugin-calls", params={"duration_min": 1000})
        assert r.json()["total"] == 1
        assert r.json()["items"][0]["task_id"] == "t_5516c"
        r = cli.get("/api/obs/plugin-calls", params={"since": _iso(NOW - timedelta(minutes=45))})
        assert r.json()["total"] == 1 and r.json()["items"][0]["task_id"] == "t_5516c"
        r = cli.get("/api/obs/plugin-calls", params={"until": _iso(NOW - timedelta(minutes=90))})
        assert r.json()["total"] == 2
        r = cli.get("/api/obs/plugin-calls",
                    params={"plugin": MARK + "-b", "q": "health"})
        assert r.json()["total"] == 1
        p1 = cli.get("/api/obs/plugin-calls", params={"limit": 2, "offset": 0}).json()
        p2 = cli.get("/api/obs/plugin-calls", params={"limit": 2, "offset": 2}).json()
        assert len(p1["items"]) == 2 and len(p2["items"]) == 2
        assert {it["id"] for it in p1["items"]}.isdisjoint({it["id"] for it in p2["items"]})
        assert MARK + "-a" in p1["facets"]["plugins"]
        r = cli.get("/api/obs/plugin-calls", params={"repo": "org/pg-theirs"})
        assert r.status_code == 404, r.text
    finally:
        _drop_override()


def test_route_detail_empty_scope_returns_empty():
    cli = _client({"id": 875454, "username": "nobody", "org_id": 0})
    try:
        r = cli.get("/api/obs/plugin-calls")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["total"] == 0 and j["items"] == []
    finally:
        _drop_override()



def _mk_cred(name, scope="global", owner_name=""):
    import hashlib
    from src.kernel.session_manager import db, db_lock
    h = hashlib.sha256(name.encode()).hexdigest()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status)"
                  " VALUES (?,?,?,?,?,'active')", (h, MARK + name, "dev-" + MARK, scope, owner_name))
        db.commit()
        c.execute("SELECT id FROM runtime_credentials WHERE token_hash=?", (h,))
        return int(c.fetchone()[0])


def _mk_engine(cred_id, name, display_name="", installed=1, status="online",
               healthy=1, last_seen=None):
    from src.kernel.session_manager import db, db_lock
    full = MARK + "-" + name
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`,"
                  " version, healthy, installed, status, last_seen_at, scope, owner_id)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?,'')",
                  (cred_id, full, display_name, "", "1.0", healthy, installed,
                   status, last_seen or _iso(NOW), "global"))
        db.commit()
        c.execute("SELECT id FROM agent_runtimes WHERE name=?", (full,))
        return int(c.fetchone()[0])


def _mk_registry(name, version="1.0.0", display_name="", status="installed"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_plugin_registry (name, version, display_name, status, source)"
                  " VALUES (?,?,?,?,'market')", (MARK + "-" + name, version, display_name, status))
        db.commit()


def _self_report_cols():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        return [r[1] for r in db.cursor().execute("PRAGMA table_info(agent_runtimes)").fetchall()]


def _set_self_report(runtime_id, payload):
    import json as _json
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET installed_plugins=? WHERE id=?",
                  (_json.dumps(payload), runtime_id))
        db.commit()


def test_route_coverage_registry_rows_and_missing_cells_without_self_report():
    cred = _mk_cred("cov1")
    _mk_engine(cred, "eng1", display_name="Engine One")
    _mk_registry("cov-a", version="1.2.0", display_name="Cov A")
    _mk_registry("cov-b", status="disabled")
    if "installed_plugins" in _self_report_cols():
        pytest.skip("installed_plugins 列已存在（前置用例未恢复），缺列态无法验证")
    cli = _client(_user())
    try:
        r = cli.get("/api/obs/plugin-coverage")
        assert r.status_code == 200, r.text
        j = r.json()
        assert len(j["engines"]) == 1
        eng = j["engines"][0]
        assert eng["runtime_id"] > 0 and eng["engine_name"] == "Engine One"
        assert eng["status"] == "online" and eng["healthy"] is True and eng["last_seen_at"]
        by_name = {row["plugin"]: row for row in j["rows"]}
        assert MARK + "-cov-a" in by_name
        assert MARK + "-cov-b" not in by_name, "include_disabled=false 默认剔除 disabled"
        row = by_name[MARK + "-cov-a"]
        assert row["version"] == "1.2.0" and row["status"] == "installed"
        cell = row["cells"][str(eng["runtime_id"])]
        assert cell == {"presence": "missing", "version": "", "source": "runtime_self_report"}
    finally:
        _drop_override()


def test_route_coverage_self_report_present_and_include_disabled():
    import json as _json
    from src.kernel.session_manager import db, db_lock
    cred = _mk_cred("cov2")
    e1 = _mk_engine(cred, "eng2", display_name="Engine Two")
    other_cred = _mk_cred("cov3", scope="user", owner_name="someone-else")
    _mk_engine(other_cred, "eng3")
    _mk_engine(cred, "eng4", installed=0, status="offline", healthy=0)
    _mk_registry("cov-c")
    _mk_registry("cov-d", status="disabled")
    try:
        with db_lock:
            c = db.cursor()
            cols = _self_report_cols()
            if "installed_plugins" not in cols:
                c.execute("ALTER TABLE agent_runtimes ADD COLUMN installed_plugins TEXT DEFAULT '[]'")
            db.commit()
        _set_self_report(e1, [{"name": MARK + "-cov-c", "version": "9.9.9"}])
        cli = _client(_user())
        try:
            r = cli.get("/api/obs/plugin-coverage")
            assert r.status_code == 200, r.text
            j = r.json()
            engine_ids = [e["runtime_id"] for e in j["engines"]]
            assert len(j["engines"]) == 1, "他人凭据引擎与 installed=0 引擎不得出现"
            assert engine_ids == [e1]
            by_name = {row["plugin"]: row for row in j["rows"]}
            cell = by_name[MARK + "-cov-c"]["cells"][str(e1)]
            assert cell == {"presence": "present", "version": "9.9.9",
                            "source": "runtime_self_report"}, "自报只是线索，安装事实仍在注册表行"
            assert MARK + "-cov-d" not in by_name
            r = cli.get("/api/obs/plugin-coverage", params={"include_disabled": "true"})
            j2 = r.json()
            by_name2 = {row["plugin"]: row for row in j2["rows"]}
            d = by_name2[MARK + "-cov-d"]
            assert d["status"] == "disabled"
            assert d["cells"][str(e1)]["presence"] == "missing"
            assert by_name2[MARK + "-cov-c"]["cells"][str(e1)]["presence"] == "present"
            r = cli.get("/api/obs/plugin-coverage", params={"repo": "org/pg-theirs"})
            assert r.status_code == 404, r.text
        finally:
            _drop_override()
    finally:
        try:
            with db_lock:
                c = db.cursor()
                c.execute("ALTER TABLE agent_runtimes DROP COLUMN installed_plugins")
                db.commit()
        except Exception:
            pass


def test_route_coverage_empty_state():
    cli = _client(_user())
    try:
        r = cli.get("/api/obs/plugin-coverage")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["engines"] == [] and j["rows"] == []
    finally:
        _drop_override()



_FRONTEND = os.path.join(os.path.dirname(__file__), "..", "..",
                         "src", "api", "frontend")
OBS_VUE = os.path.join(_FRONTEND, "app", "src", "views", "ObservabilityView.vue")
LOCALES = os.path.join(_FRONTEND, "shell", "locales")


def _vue_src():
    with open(OBS_VUE, encoding="utf-8") as fh:
        return fh.read()


def test_vue_plugins_section_calls_three_endpoints():
    src = _vue_src()
    assert "'overview', 'devices', 'inspect', 'plugins'" in src, "大 Tab 清单未注册 plugins"
    assert "'overview', 'devices', 'inspect', 'plugins'].includes(" in src, \
        "onMounted initialSection 白名单未放行 plugins"
    assert "'/obs/plugin-calls/summary?" in src
    assert "'/obs/plugin-calls?" in src, "明细端点未调用"
    assert "'/obs/plugin-coverage'" in src


def test_vue_plugins_block_no_hardcoded_chinese():
    import re
    src = _vue_src()
    block = src.split("section === 'plugins'", 1)[1].split("</template>", 1)[0]
    visible = "\n".join(ln for ln in block.splitlines() if "<!--" not in ln)
    assert not re.search(r"[\u4e00-\u9fff]", visible), "插件分区模板出现硬编码中文"


_PG_KEYS = (
    "title", "hint", "kpi_calls", "kpi_failed", "kpi_plugins", "kpi_fail_rate",
    "chart_trend", "chart_calls", "chart_failed",
    "stats_title", "stats_plugin", "stats_calls", "stats_failed", "stats_rate",
    "stats_avg", "stats_last",
    "detail_title", "detail_hint", "col_time", "col_plugin", "col_command",
    "col_adapter", "col_duration", "col_exit", "col_outcome", "col_task",
    "col_engine", "col_repo", "col_error",
    "filter_plugin", "filter_all", "filter_outcome", "search_ph", "count_text",
    "prev_page", "next_page", "empty",
    "cov_title", "cov_hint", "cov_col_plugin", "cov_col_version", "cov_col_status",
    "cov_show_disabled", "cov_present", "cov_missing", "cov_no_engines", "cov_offline",
    "cov_empty",
    "outcome_success", "outcome_failed", "outcome_timeout",
)


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_locale_pg_keys_present(lang):
    import json
    path = os.path.join(LOCALES, lang, "observability.json")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["section"]["plugins"], f"{lang}: section.plugins 缺失"
    assert data["view_hint"]["plugins"], f"{lang}: view_hint.plugins 缺失"
    pg = data["pg"]
    for key in _PG_KEYS:
        assert isinstance(pg.get(key), str) and pg[key].strip(), \
            f"{lang}/observability.json 缺 pg.{key}"
