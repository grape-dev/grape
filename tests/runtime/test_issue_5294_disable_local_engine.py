import datetime

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es
from src.domains.runtime import public as rt_public

ENV = "GRAPE_DISABLE_LOCAL_ENGINE"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("GRAPE_MODE", raising=False)
    monkeypatch.delenv("GRAPE_ENV", raising=False)
    monkeypatch.delenv("GRAPE_PROVIDER_MODE", raising=False)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        db.commit()
    es._resolve_local_cache.clear()
    # Synthetic fixture repo has no VCS token; mark it public so the new
    # private-repo fail-closed dispatch guard does not mask these engine
    # selection tests (production privacy policy is unchanged).
    from src.domains.runtime.engine import repo_dispatch_policy as _rdp
    _real_repo_is_private = _rdp.repo_is_private
    _real_es_repo_is_private = es.repo_is_private
    monkeypatch.setattr(
        _rdp, "repo_is_private",
        lambda rk: False if str(rk) in ("grape-dev/grape", "gitcode:grape-dev/grape")
        else _real_repo_is_private(rk))
    monkeypatch.setattr(
        es, "repo_is_private",
        lambda rk: False if str(rk) in ("grape-dev/grape", "gitcode:grape-dev/grape")
        else _real_es_repo_is_private(rk))
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        db.commit()
    es._resolve_local_cache.clear()


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_cred(name, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            ("h" + name, name, "dev-" + name, scope, owner_id, "tester"))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, *, credential_id, status="online", healthy=1, installed=1,
               scope="global", owner_id="", last_seen=None, host_name=""):
    ls = last_seen if last_seen is not None else _now()
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
                "installed, last_seen_at, scope, owner_id, host_name) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (name, name, credential_id, status, healthy, installed, ls, scope, owner_id, host_name))
        except Exception:
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
                "installed, last_seen_at, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (name, name, credential_id, status, healthy, installed, ls, scope, owner_id))
        rid = c.lastrowid
        c.execute("INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)",
                  (rid,))
        db.commit()
        return rid


class TestFlagParsing:
    def test_default_off_keeps_recognition(self):
        assert es.disable_recognize_local_engine({}) is False
        assert es.local_engine_recognition_enabled({}) is True

    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", "on", "yes", " y ", "True"])
    def test_truthy_values_disable(self, monkeypatch, raw):
        monkeypatch.setenv(ENV, raw)
        assert es.disable_recognize_local_engine({}) is True
        assert es.local_engine_recognition_enabled({}) is False

    @pytest.mark.parametrize("raw", ["", "0", "false", "off", "no", "  ", "disabled?"])
    def test_falsy_values_keep_recognition(self, monkeypatch, raw):
        monkeypatch.setenv(ENV, raw)
        assert es.disable_recognize_local_engine({}) is False
        assert es.local_engine_recognition_enabled({}) is True

    def test_config_key_true(self):
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": True}) is True
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": "true"}) is True
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": 1}) is True

    def test_config_key_false_or_missing(self):
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": False}) is False
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": 0}) is False
        assert es.disable_recognize_local_engine({"enabled": True}) is False


    def test_cluster_mode_defaults_to_disabled(self, monkeypatch):
        monkeypatch.setenv("GRAPE_MODE", "cluster")
        assert es.disable_recognize_local_engine({}) is True
        assert es.local_engine_recognition_enabled({}) is False

    def test_non_cluster_mode_keeps_recognition(self, monkeypatch):
        monkeypatch.setenv("GRAPE_MODE", "single")
        assert es.disable_recognize_local_engine({}) is False

    @pytest.mark.parametrize("key,value", [
        ("GRAPE_ENV", "prod"),
        ("GRAPE_ENV", "production"),
        ("GRAPE_PROVIDER_MODE", "remote"),
    ])
    def test_production_deployment_defaults_to_disabled(self, monkeypatch, key, value):
        monkeypatch.setenv(key, value)
        assert es.disable_recognize_local_engine({}) is True
        assert es.local_engine_recognition_enabled({}) is False

    def test_production_env_cannot_be_re_enabled_by_falsy_env(self, monkeypatch):
        monkeypatch.setenv(ENV, "0")
        monkeypatch.setenv("GRAPE_ENV", "prod")
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": False}) is True

    def test_cluster_mode_cannot_be_re_enabled_by_falsy_env(self, monkeypatch):
        monkeypatch.setenv(ENV, "0")
        monkeypatch.setenv("GRAPE_MODE", "cluster")
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": False}) is True

    def test_env_overrides_config(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": False}) is True
        monkeypatch.setenv(ENV, "0")
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": False}) is False
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": True}) is True

    def test_config_file_source(self, monkeypatch, tmp_path):
        cfg_file = tmp_path / "engine-selection.json"
        cfg_file.write_text('{"enabled": true}', encoding="utf-8")
        monkeypatch.setattr(es, "_ENGINE_SELECTION_PATH", str(cfg_file))
        assert es.disable_recognize_local_engine() is False
        cfg_file.write_text('{"enabled": true, "disable_recognize_local_engine": true}', encoding="utf-8")
        assert es.disable_recognize_local_engine() is True


class TestReadPaths:
    def test_query_local_scope_empty_when_disabled(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert [m["runtime_id"] for m in es.query_engines("owner/repo", "local")] == [loc]
        monkeypatch.setenv(ENV, "1")
        assert es.query_engines("owner/repo", "local") == []
        assert len(es.query_engines("owner/repo", "global")) == 1

    def test_apply_filters_drops_local(self, monkeypatch):
        members = [{"runtime_id": 1, "name": "opencode", "credential_id": 0,
                    "installed": True, "healthy": True, "status": "online",
                    "last_seen_at": _now(), "scope": "local"},
                   {"runtime_id": 2, "name": "opencode-g", "credential_id": 7,
                    "installed": True, "healthy": True, "status": "online",
                    "last_seen_at": _now(), "scope": "global"}]
        cfg = es.load_engine_selection()
        assert [m["runtime_id"] for m in es._apply_filters(members, cfg)] == [1, 2]
        cfg = dict(cfg, disable_recognize_local_engine=True)
        assert [m["runtime_id"] for m in es._apply_filters(members, cfg)] == [2]

    def test_snapshot_drops_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        rem = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        rids = [m["runtime_id"] for m in es._all_engines_snapshot()]
        assert loc in rids and rem in rids
        monkeypatch.setenv(ENV, "true")
        rids = [m["runtime_id"] for m in es._all_engines_snapshot()]
        assert loc not in rids and rem in rids

    def test_scene_binding_ids_drop_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        assert [m["runtime_id"] for m in es._engines_by_ids([loc], "owner/repo",
                                                            es.load_engine_selection())] == [loc]
        monkeypatch.setenv(ENV, "1")
        assert es._engines_by_ids([loc], "owner/repo", es.load_engine_selection()) == []

    def test_selector_candidates_drop_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        selector = {"tags": ["all"]}
        matched, _ = es.selector_candidate_engines(selector, "")
        assert loc in [m["runtime_id"] for m in matched]
        monkeypatch.setenv(ENV, "1")
        matched, _ = es.selector_candidate_engines(selector, "")
        assert loc not in [m["runtime_id"] for m in matched]

    def test_search_engines_uids_drop_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?", ("uid-local", loc))
            db.commit()
        assert [m["runtime_id"] for m in es._engines_by_uids(["uid-local"], "owner/repo")] == [loc]
        monkeypatch.setenv(ENV, "1")
        assert es._engines_by_uids(["uid-local"], "owner/repo") == []


class TestDispatch:
    def test_pick_local_engine_unavailable(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0, host_name="host-a")
        assert es._pick_local_engine(0) == loc
        monkeypatch.setenv(ENV, "1")
        assert es._pick_local_engine(0) is None

    def test_default_engine_skips_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_default_engine("owner/repo") == glob_eng
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_default_engine("owner/repo") == glob_eng
        with db_lock:
            db.cursor().execute("DELETE FROM agent_runtimes WHERE id=?", (glob_eng,))
            db.commit()
        assert es.resolve_default_engine("owner/repo") is None

    def test_default_engine_none_when_only_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        assert es.resolve_default_engine("owner/repo") == loc
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_default_engine("owner/repo") is None

    def test_resolve_local_engine_falls_back_to_global(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_local_engine() == loc
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_local_engine() == glob_eng

    def test_resolve_local_engine_none_when_only_local(self, monkeypatch):
        _mk_engine("opencode", credential_id=0)
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_local_engine() is None

    def test_resolve_cache_not_reused_across_flip(self, monkeypatch):
        _mk_engine("opencode", credential_id=0)
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_local_engine() != glob_eng
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_local_engine() == glob_eng

    def test_chat_engine_skips_local(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0, host_name="host-a")
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_chat_engine(0, agent_type="chat") in (loc, glob_eng)
        monkeypatch.setenv(ENV, "1")
        assert es.resolve_chat_engine(0, agent_type="chat") == glob_eng


class TestWritePathAndRollback:
    def _probe_payload(self):
        return [{"name": "opencode", "display_name": "opencode", "installed": True,
                 "healthy": True, "cli_path": "/usr/bin/opencode", "version": "1.0.0",
                 "pip_package": "opencode", "local_skills": []}]

    def test_upsert_short_circuit_when_disabled(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        out = rt_public.upsert_local_runtimes(self._probe_payload(), "global", "", "host-a", _now())
        assert out.get("skipped") is True
        assert out["inserted"] == 0 and out["upserted"] == 0
        with db_lock:
            row = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=0").fetchone()
        assert row[0] == 0

    def test_upsert_writes_when_enabled(self):
        out = rt_public.upsert_local_runtimes(self._probe_payload(), "global", "", "host-a", _now())
        assert out["inserted"] == 1
        with db_lock:
            row = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=0").fetchone()
        assert row[0] == 1

    def test_rollback_restores_without_duplicate_rows(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rt_public.upsert_local_runtimes(self._probe_payload(), "global", "", "host-a", _now())
        monkeypatch.delenv(ENV, raising=False)
        out = rt_public.upsert_local_runtimes(self._probe_payload(), "global", "", "host-a", _now())
        assert out["inserted"] == 1
        assert out["upserted"] == 0
        with db_lock:
            c = db.cursor()
            cnt = c.execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=0").fetchone()[0]
        assert cnt == 1
        rid = es._all_engines_snapshot()[0]["runtime_id"]
        monkeypatch.setenv(ENV, "1")
        rt_public.upsert_local_runtimes(self._probe_payload(), "global", "", "host-a", _now())
        with db_lock:
            c = db.cursor()
            rows = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0").fetchall()
        assert [r[0] for r in rows] == [rid]

    def test_dashboard_local_runtimes_empty_when_disabled(self, monkeypatch):
        _mk_engine("opencode", credential_id=0, host_name="host-a")
        assert len(rt_public.dashboard_local_runtimes()) == 1
        monkeypatch.setenv(ENV, "1")
        assert rt_public.dashboard_local_runtimes() == []

    def test_ensure_default_runtime_disabled(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        out = rt_public.ensure_default_runtime("opencode", "opencode", 1, "", "", 0, "opencode", "global")
        assert out["id"] == 0 and out["created"] is False and out.get("disabled") is True
        with db_lock:
            row = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=0").fetchone()
        assert row[0] == 0

class TestNumericFlagTightening:
    def test_numeric_values_other_than_one_keep_recognition(self):
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": 1}) is True
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": 2}) is False
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": -1}) is False
        assert es.disable_recognize_local_engine({"disable_recognize_local_engine": 0.5}) is False


class TestExecutionPaths:
    def test_local_claimer_discovery_empty_when_disabled(self, monkeypatch):
        from src.domains.runtime.engine import local_claimer as lc

        loc = _mk_engine("opencode", credential_id=0)
        assert loc in lc._local_direct_engine_ids()
        monkeypatch.setenv(ENV, "1")
        assert lc._local_direct_engine_ids() == []

    def test_touch_direct_engines_noop_when_disabled(self, monkeypatch):
        from src.domains.runtime.engine import local_claimer as lc

        old = "2020-01-01T00:00:00+00:00"
        loc = _mk_engine("opencode", credential_id=0, last_seen=old)
        monkeypatch.setenv(ENV, "1")
        assert lc._touch_direct_engines([loc]) == 0
        with db_lock:
            row = db.cursor().execute(
                "SELECT last_seen_at FROM agent_runtimes WHERE id=?", (loc,)).fetchone()
        assert row[0].startswith("2020-01-01")


class TestDeviceViewFilter:
    def test_runtime_devices_helper_drops_local(self, monkeypatch):
        from src.domains.mgmt.routes import settings as st

        rows = [{"runtime_id": 1, "credential_id": 0},
                {"runtime_id": 2, "credential_id": 7}]
        assert st._hide_local_engine_runtimes(rows) == rows
        monkeypatch.setenv(ENV, "1")
        assert [r["runtime_id"] for r in st._hide_local_engine_runtimes(rows)] == [2]


class TestMgmtCompatBypass:
    def test_get_local_direct_runtime_id_disabled(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db

        _mk_engine("opencode", credential_id=0)
        assert user_db.get_local_direct_runtime_id("opencode") is not None
        monkeypatch.setenv(ENV, "1")
        assert user_db.get_local_direct_runtime_id("opencode") is None

    def test_ensure_default_runtime_disabled(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db

        loc = _mk_engine("opencode", credential_id=0)
        monkeypatch.setenv(ENV, "1")
        assert user_db.ensure_default_runtime("opencode") is None
        with db_lock:
            cnt = db.cursor().execute(
                "SELECT COUNT(*) FROM agent_runtimes WHERE id=?", (loc,)).fetchone()[0]
        assert cnt == 1


class TestRuntimeIdByNameBypass:

    def test_local_row_not_resolved_when_disabled(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db

        loc = _mk_engine("opencode", credential_id=0)
        assert user_db.get_runtime_id_by_name("opencode", "global", "") == loc
        monkeypatch.setenv(ENV, "1")
        assert user_db.get_runtime_id_by_name("opencode", "global", "") is None

    def test_same_name_worker_row_still_resolves(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db

        _mk_engine("opencode", credential_id=0, last_seen="2026-01-01T00:00:00+00:00")
        cid = _mk_cred("worker-opencode", scope="global", owner_id="")
        worker = _mk_engine("opencode", credential_id=cid, status="offline",
                            last_seen="2025-01-01T00:00:00+00:00")
        assert user_db.get_runtime_id_by_name("opencode", "global", "") != worker
        monkeypatch.setenv(ENV, "1")
        assert user_db.get_runtime_id_by_name("opencode", "global", "") == worker


class TestDispatchFallbackBypass:

    def test_fallback_local_engine_unavailable(self, monkeypatch):
        loc = _mk_engine("opencode", credential_id=0)
        assert es.pick_engine("grape-dev/grape", "coding", fallback_runtime_id=loc) == loc
        monkeypatch.setenv(ENV, "1")
        assert es.pick_engine("grape-dev/grape", "coding", fallback_runtime_id=loc) is None

    def test_fallback_worker_engine_kept(self, monkeypatch):
        cid = _mk_cred("worker-cred", scope="global", owner_id="")
        worker = _mk_engine("opencode", credential_id=cid, status="offline")
        monkeypatch.setenv(ENV, "1")
        assert es.pick_engine("grape-dev/grape", "coding",
                             fallback_runtime_id=worker) == worker


class TestPipelineAutoPickGuard:

    def test_sql_fragment_and_reason_default_off(self):
        from src.domains.runtime.pipeline import event_pipeline as ep

        assert ep._auto_pick_excl_local_sql_5294() == ""
        assert ep._engine_unavailable_reason_5294() == (
            "无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎")

    def test_sql_fragment_and_reason_when_on(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep

        monkeypatch.setenv(ENV, "1")
        assert ep._auto_pick_excl_local_sql_5294() == " AND credential_id<>0"
        reason = ep._engine_unavailable_reason_5294()
        assert reason.startswith("无可用引擎（engine_unavailable）")
        assert "disable_recognize_local_engine" in reason

    def test_auto_pick_queries_consume_fragment(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep

        src = (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))
        # target base and this branch both contain 3 placeholder sites
        assert src.count("{_excl_local_5294}") == 3


class TestScenePrecheckSameCriterion:

    @staticmethod
    def _rows():
        return [
            {"runtime_id": 1, "status": "online", "healthy": True, "installed": True,
             "credential_id": 0, "last_seen_at": _now(), "scope": "global",
             "owner_id": "", "owner_name": ""},
            {"runtime_id": 2, "status": "online", "healthy": True, "installed": True,
             "credential_id": 5, "last_seen_at": _now(), "scope": "global",
             "owner_id": "", "owner_name": ""},
        ]

    def test_available_engines_drop_local(self, monkeypatch):
        from src.domains.runtime import scene_precheck as sp

        assert [r["runtime_id"] for r in sp._available_engines(self._rows())] == [1, 2]
        monkeypatch.setenv(ENV, "1")
        assert [r["runtime_id"] for r in sp._available_engines(self._rows())] == [2]

    def test_only_local_yields_no_candidates(self, monkeypatch):
        from src.domains.runtime import scene_precheck as sp

        monkeypatch.setenv(ENV, "1")
        assert sp._available_engines([self._rows()[0]]) == []


class TestFirstOnlineRuntimeBypass:

    def test_local_row_selected_when_off(self):
        loc = _mk_engine("opencode", credential_id=0)
        assert rt_public.first_online_runtime()[0] == loc

    def test_local_row_skipped_when_on(self, monkeypatch):
        _mk_engine("opencode", credential_id=0)
        monkeypatch.setenv(ENV, "1")
        assert rt_public.first_online_runtime() is None

    def test_worker_row_kept_when_on(self, monkeypatch):
        cid = _mk_cred("worker-opencode")
        worker = _mk_engine("opencode", credential_id=cid)
        _mk_engine("opencode", credential_id=0)
        monkeypatch.setenv(ENV, "1")
        row = rt_public.first_online_runtime()
        assert row and row[0] == worker

    def test_a2a_empty_pick_reason_names_switch(self):
        import inspect
        from src.domains.runtime import a2a_dispatch as ad

        src = inspect.getsource(ad)
        assert "_local_engine_hidden_5294" in src
        assert "本机直连引擎不参与派发" in src


class TestSmartRecommendBroadcastPool:

    def test_pool_sql_excludes_local(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep

        src = (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))
        assert ("SELECT id FROM agent_runtimes WHERE name='opencode' \"" in src
                or "name='opencode' " in src)
        assert "AND status='online'{_excl_local_5294}" in src

    def test_no_remote_online_engine_predicate(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep

        _mk_engine("opencode", credential_id=0)
        assert ep._no_remote_online_engine_5294() is False
        monkeypatch.setenv(ENV, "1")
        assert ep._no_remote_online_engine_5294() is True
        cid = _mk_cred("worker-cred")
        _mk_engine("codearts", credential_id=cid)
        assert ep._no_remote_online_engine_5294() is False

    def test_pool_black_hole_fails_instead_of_enqueue(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep

        src = (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))
        assert "_rec_no_claimant_5294" in src
        assert "智能推荐任务无远端引擎可认领" in src


class TestFailureWordingMentionsSwitch:

    def test_pick_failure_reason_uses_single_source(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep

        src = (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))
        assert "_fail_event(seq, _private_fail_reason or _engine_unavailable_reason_5294())" in src

    def test_scene_all_offline_reason_appends_switch(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep

        src = (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))
        assert "_no_remote_online_engine_5294()" in src
        assert "本机直连引擎不参与派发，请配置 worker 引擎后重派" in src

    def test_scene_precheck_only_local_names_switch(self, monkeypatch):
        from src.domains.runtime import scene_precheck as sp

        loc = _mk_engine("opencode", credential_id=0)
        cfg = sp._default_config()
        problems: list = []
        sp._check_engine_binding("coding", [loc], "scene-x", "grape-dev/grape",
                                 set(), set(), cfg, problems)
        assert problems == []

        problems = []
        monkeypatch.setenv(ENV, "1")
        sp._check_engine_binding("coding", [loc], "scene-x", "grape-dev/grape",
                                 set(), set(), cfg, problems)
        assert problems and problems[0]["reason_code"] == "engine_all_offline"
        assert "disable_recognize_local_engine" in problems[0]["message"]
        assert "worker" in problems[0]["suggestion"]

    def test_scene_precheck_offline_message_unchanged_for_worker_rows(self, monkeypatch):
        from src.domains.runtime import scene_precheck as sp

        cid = _mk_cred("worker-cred")
        rid = _mk_engine("opencode", credential_id=cid, status="offline")
        cfg = sp._default_config()
        problems: list = []
        monkeypatch.setenv(ENV, "1")
        sp._check_engine_binding("coding", [rid], "scene-x", "grape-dev/grape",
                                 set(), set(), cfg, problems)
        assert problems and "全部离线或健康分不足" in problems[0]["message"]
        assert "disable_recognize_local_engine" not in problems[0]["message"]


class TestByNameQueryRegistry:

    def test_excl_local_query_keys_registered(self):
        assert "runtime_id_by_name_scope_owner_excl_local" in rt_public._ANY_QUERIES
        assert "agent_runtimes_145cfe_excl_local" in rt_public._READ_QUERIES

    def test_no_unused_excl_local_variant(self):
        unused = [k for k in rt_public._ANY_QUERIES
                  if k.endswith("_excl_local")
                  and k != "runtime_id_by_name_scope_owner_excl_local"]
        assert unused == []

    def test_excl_local_variant_excludes_local_row(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db

        loc = _mk_engine("opencode", credential_id=0)
        assert user_db.get_runtime_id_by_name("opencode", "global", "") == loc
        monkeypatch.setenv(ENV, "1")
        assert user_db.get_runtime_id_by_name("opencode", "global", "") is None


def test_disable_short_circuits_without_reading_config(monkeypatch):
    monkeypatch.setenv("GRAPE_ENV", "prod")

    def _boom():
        raise AssertionError("load_engine_selection should not be called")

    monkeypatch.setattr(es, "load_engine_selection", _boom)
    assert es.disable_recognize_local_engine() is True


def test_load_engine_selection_caches_until_file_changes(monkeypatch, tmp_path):
    import builtins

    path = tmp_path / "engine-selection.json"
    path.write_text('{"disable_recognize_local_engine": true}', encoding="utf-8")
    monkeypatch.setattr(es, "_ENGINE_SELECTION_PATH", str(path))
    monkeypatch.setattr(es, "_SELECTION_CACHE", {"key": None, "cfg": None})
    real_open = builtins.open
    opens = []

    def counting_open(file, *a, **kw):
        if str(file) == str(path):
            opens.append(1)
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", counting_open)
    assert es.load_engine_selection()["disable_recognize_local_engine"] is True
    assert es.load_engine_selection()["disable_recognize_local_engine"] is True
    assert len(opens) == 1, "同 mtime/size 下必须复用缓存，不重复读盘"


def test_chat_guard_reuses_prefetched_credential_id(monkeypatch):
    from src.domains.runtime.routes import chat as chat_routes
    from src.domains.runtime.engine import service as rt_service

    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.disable_recognize_local_engine",
        lambda: True)
    monkeypatch.setattr(
        rt_service, "runtime_credential_id",
        lambda rid: (_ for _ in ()).throw(AssertionError("must not re-query credential_id")))
    assert chat_routes._chat_local_direct_blocked(7, credential_id=0) is True
    assert chat_routes._chat_local_direct_blocked(7, credential_id=12) is False


def test_runtime_execution_kind_uses_provided_credential_id(monkeypatch):
    from src.domains.runtime.engine import service as rt_service

    monkeypatch.setattr(rt_service, "get_execution_mode", lambda: "auto")
    monkeypatch.setattr(
        rt_service, "runtime_credential_id",
        lambda rid: (_ for _ in ()).throw(AssertionError("must not query when cid provided")))
    assert rt_service.runtime_execution_kind(7, credential_id=0) == rt_service.EXEC_MODE_DIRECT
