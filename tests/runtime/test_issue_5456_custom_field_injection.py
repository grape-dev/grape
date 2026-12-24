"""Issue #5456：custom_fields 密文/非密一致注入 + 可区分缺失原因码 + 脱敏。

契约：
1. `is_secret=true` 与同级非密字段在场景注入/autopilot 注入链路中一致进 env；
2. 缺失信号可区分「场景/任务未配置」（scene_custom_field_not_configured）与
   「已配置但注入链路丢失」（scene_custom_field_injection_lost），附字段名；
3. 审计/自查输出不含字段值（密文与非密同构脱敏）；
4. autopilot 更新时密文占位/空值不得静默清空旧值（原始丢失根因）。
"""
import json
import logging
import sqlite3
import threading

import pytest

from src.kernel.scene_custom_env import (
    FIELD_STATUS_INJECTED,
    FIELD_STATUS_INJECTED_EMPTY,
    FIELD_STATUS_INJECTION_LOST,
    FIELD_STATUS_NOT_CONFIGURED,
    FIELD_STATUS_REJECTED,
    FIELD_STATUS_SCOPE_EXCLUDED,
    FIELD_STATUS_UNKNOWN,
    FIELD_STATUS_REASON_AUDIT_UNAVAILABLE,
    SCENE_CUSTOM_FIELD_INJECTION_LOST,
    SCENE_CUSTOM_FIELD_NOT_CONFIGURED,
    SCENE_CUSTOM_FIELD_REJECTED,
    audit_custom_field_injection,
    log_injection_audit,
    rejected_field_names,
    scope_excluded_field_names,
)

REPO_KEY = "gitcode:octo/issue5456"


class TestAuditClassification:

    def test_secret_and_plain_injected_equally_and_redacted(self):
        configured = [
            {"name": "PLAIN_FLAG", "value": "on", "is_secret": False},
            {"name": "REPORT_TOKEN", "value": "super-secret", "is_secret": True},
        ]
        env = {"PLAIN_FLAG": "on", "REPORT_TOKEN": "super-secret"}
        audit = audit_custom_field_injection(None, configured, env)
        by_name = {a["name"]: a for a in audit}
        assert by_name["PLAIN_FLAG"]["status"] == FIELD_STATUS_INJECTED
        assert by_name["REPORT_TOKEN"]["status"] == FIELD_STATUS_INJECTED
        assert by_name["REPORT_TOKEN"]["is_secret"] is True
        dumped = json.dumps(audit, ensure_ascii=False)
        assert "super-secret" not in dumped, "审计不得回传字段值"
        assert '"value"' not in dumped

    def test_configured_but_missing_is_injection_lost(self):
        configured = [{"name": "REPORT_TOKEN", "value": "x", "is_secret": True}]
        audit = audit_custom_field_injection(None, configured, {})
        item = audit[0]
        assert item["status"] == FIELD_STATUS_INJECTION_LOST
        assert item["reason_code"] == SCENE_CUSTOM_FIELD_INJECTION_LOST

    def test_not_configured_is_distinguishable(self):
        audit = audit_custom_field_injection(["EXPECTED_TOKEN"], [], {})
        item = audit[0]
        assert item["status"] == FIELD_STATUS_NOT_CONFIGURED
        assert item["reason_code"] == SCENE_CUSTOM_FIELD_NOT_CONFIGURED
        assert item["configured"] is False

    def test_empty_injected_value_is_not_lost(self):
        configured = [{"name": "EMPTY_FLAG", "value": ""}]
        audit = audit_custom_field_injection(None, configured, {"EMPTY_FLAG": ""})
        item = audit[0]
        assert item["injected"] is True
        assert item["status"] == FIELD_STATUS_INJECTED_EMPTY
        assert item["reason_code"] == ""

    def test_scope_excluded_field_is_not_lost(self):
        configured = [
            {"name": "QA_TOKEN", "value": "x", "scope": ["qa"]},
            {"name": "PLAIN_FLAG", "value": "on", "scope": ["all"]},
        ]
        excluded = scope_excluded_field_names(configured, "coding")
        assert excluded == ["QA_TOKEN"]
        audit = audit_custom_field_injection(
            ["QA_TOKEN", "PLAIN_FLAG"], configured, {"PLAIN_FLAG": "on"},
            scope_excluded_names=excluded)
        by_name = {a["name"]: a for a in audit}
        assert by_name["QA_TOKEN"]["status"] == FIELD_STATUS_SCOPE_EXCLUDED
        assert by_name["QA_TOKEN"]["reason_code"] == ""
        assert by_name["PLAIN_FLAG"]["status"] == FIELD_STATUS_INJECTED

    def test_invalid_or_reserved_configured_names_are_rejected_not_lost(self):
        configured = [
            {"name": "report_token", "value": "x"},
            {"name": "GRAPE_SESSION_TOKEN", "value": "x"},
            {"name": "LOST_TOKEN", "value": "x", "is_secret": True},
        ]
        rejected = rejected_field_names(configured)
        assert set(rejected) == {"report_token", "GRAPE_SESSION_TOKEN"}
        audit = audit_custom_field_injection(
            None, configured, {}, rejected_names=rejected)
        by_name = {a["name"]: a for a in audit}
        assert by_name["report_token"]["status"] == FIELD_STATUS_REJECTED
        assert by_name["report_token"]["reason_code"] == SCENE_CUSTOM_FIELD_REJECTED
        assert by_name["GRAPE_SESSION_TOKEN"]["status"] == FIELD_STATUS_REJECTED
        assert by_name["LOST_TOKEN"]["status"] == FIELD_STATUS_INJECTION_LOST

    def test_reason_codes_are_not_dead_precheck_registration(self):
        """静态 precheck 在注入前运行，不产出注入态原因码，故不登记死开关面。"""
        from src.domains.runtime.scene_precheck import REASON_CODES
        assert SCENE_CUSTOM_FIELD_NOT_CONFIGURED not in REASON_CODES
        assert SCENE_CUSTOM_FIELD_INJECTION_LOST not in REASON_CODES

    def test_log_injection_audit_reports_lost_without_values(self, caplog):
        logger = logging.getLogger("test-5456-audit")
        audit = audit_custom_field_injection(
            ["REPORT_TOKEN"], [{"name": "REPORT_TOKEN", "value": "super-secret"}], {})
        with caplog.at_level(logging.WARNING):
            lost = log_injection_audit(logger, "scene custom env injection scene=s",
                                       audit)
        assert lost == ["REPORT_TOKEN"]
        text = caplog.text
        assert "REPORT_TOKEN" in text
        assert SCENE_CUSTOM_FIELD_INJECTION_LOST in text
        assert "super-secret" not in text

    def test_dev_envelope_invalid_plaintext_returns_nonempty_status(self):
        """开发模式信封内坏明文不得回 {} + 空 status（否则审计侧不触发 degraded）。"""
        from src.domains.runtime.engine.env_extra_security import (
            ENV_EXTRA_PLAINTEXT_INVALID,
            decrypt_env_extra_with_status,
        )
        env, status = decrypt_env_extra_with_status("enc:v1:{invalid-json")
        assert env == {} and status == ENV_EXTRA_PLAINTEXT_INVALID
        assert decrypt_env_extra_with_status("enc:v1:{}") == ({}, "")


class TestSceneInjection:

    def test_secret_and_plain_injected_together(self, monkeypatch):
        import src.domains.mgmt.pipeline_config as pc
        import src.api.session_store as store
        from src.domains.runtime.pipeline import event_pipeline as ep

        monkeypatch.setattr(ep, "_resolve_scene_id", lambda *a, **k: "scene-5456",
                            raising=False)
        monkeypatch.setattr(pc, "scene_is_org_scoped", lambda _sid: False)
        monkeypatch.setattr(store, "get_scene_advanced_options", lambda *a, **k: {
            "custom_fields": [
                {"name": "PLAIN_FLAG", "value": "on"},
                {"name": "REPORT_TOKEN", "value": "super-secret", "is_secret": True},
            ],
        })

        env: dict = {}
        ep._inject_scene_env(env, REPO_KEY, "5456", "coding")
        assert env["PLAIN_FLAG"] == "on"
        assert env["REPORT_TOKEN"] == "super-secret"


def _patch_autopilot_deps(monkeypatch, tmp_path):
    from src.domains.runtime.engine import scheduler, service

    captured = {}
    monkeypatch.setattr(service, "runtime_execution_kind", lambda _id: "direct")
    monkeypatch.setattr(scheduler, "_build_autopilot_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda _id: "engine-1")
    monkeypatch.setattr("src.domains.runtime.engine.instances.runtime_instance_name",
                        lambda _id: "inst-1")
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.get_agent_workdir", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.get_agent_display_name", lambda _at: "Issue Agent")
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._resolve_bot_username", lambda _rk: "grape_bot")
    monkeypatch.setattr("src.kernel.prompt_builder.resolve_task_server_env",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "")

    def _capture(*args, **kwargs):
        captured["env_extra"] = args[12]

    monkeypatch.setattr(scheduler, "_execute_autopilot_direct", _capture)
    monkeypatch.setattr(scheduler, "_execute_autopilot_remote", _capture)
    return captured


class TestAutopilotInjection:

    def test_secret_injected_like_plain(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import scheduler

        captured = _patch_autopilot_deps(monkeypatch, tmp_path)
        task = {
            "id": 5456, "skill_name": "notice-pr",
            "custom_fields": json.dumps([
                {"name": "SCAN_BRANCH", "value": "main"},
                {"name": "GITCODE_REPORTS_TOKEN", "value": "super-secret",
                 "is_secret": True},
            ]),
        }
        scheduler._execute_autopilot_agent(REPO_KEY, task, 54560001)
        env = captured["env_extra"]
        assert env["SCAN_BRANCH"] == "main"
        assert env["GITCODE_REPORTS_TOKEN"] == "super-secret"

    def test_empty_value_still_injected(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import scheduler

        captured = _patch_autopilot_deps(monkeypatch, tmp_path)
        task = {
            "id": 5456, "skill_name": "notice-pr",
            "custom_fields": json.dumps([
                {"name": "EMPTY_FLAG", "value": ""},
            ]),
        }
        scheduler._execute_autopilot_agent(REPO_KEY, task, 54560003)
        assert "EMPTY_FLAG" in captured["env_extra"]
        assert captured["env_extra"]["EMPTY_FLAG"] == ""


class TestAutopilotSecretPreserve:

    @pytest.fixture()
    def env(self, tmp_path, monkeypatch):
        import src.domains.mgmt.routes.autopilot as ap

        conn = sqlite3.connect(str(tmp_path / "ap5456.db"))
        conn.executescript("""
        CREATE TABLE autopilot_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            repo_key TEXT DEFAULT '',
            agent_type TEXT DEFAULT 'issue',
            instruction TEXT DEFAULT '',
            skill_name TEXT DEFAULT '',
            cron TEXT DEFAULT '0 9 * * *',
            max_retry INTEGER DEFAULT 3,
            enabled INTEGER DEFAULT 1,
            last_run_at TEXT DEFAULT '',
            next_run_at TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            created_by INTEGER DEFAULT 0,
            engine_runtime_ids TEXT DEFAULT '',
            custom_fields TEXT DEFAULT '',
            work_branch TEXT DEFAULT '',
            engine_runtime_uids TEXT DEFAULT '',
            dispatch_state TEXT NOT NULL DEFAULT '',
            dispatch_state_reason TEXT NOT NULL DEFAULT '',
            dispatch_state_at TEXT NOT NULL DEFAULT ''
        );
        """)
        conn.execute(
            "INSERT INTO autopilot_tasks (id, name, custom_fields) VALUES (7, 'notice-pr', ?)",
            (json.dumps([
                {"name": "SCAN_BRANCH", "value": "main"},
                {"name": "GITCODE_REPORTS_TOKEN", "value": "old-secret",
                 "is_secret": True},
            ]),))
        conn.commit()
        monkeypatch.setattr(ap, "db", conn, raising=True)
        monkeypatch.setattr(ap, "db_lock", threading.RLock(), raising=True)
        monkeypatch.setattr(ap, "_check_task_access",
                            lambda u, tid: {"id": tid, "repo_key": ""}, raising=True)
        import src.domains.mgmt.public as mgmt_public
        monkeypatch.setattr(
            mgmt_public, "autopilot_task_custom_fields_any",
            lambda tid: (lambda r: r[0] if r else None)(conn.execute(
                "SELECT custom_fields FROM autopilot_tasks WHERE id=?", (tid,)
            ).fetchone()), raising=True)
        user = {"id": 1, "username": "alice", "auth_type": "session_token"}
        return conn, ap, user

    def _fields(self, conn):
        row = conn.execute(
            "SELECT custom_fields FROM autopilot_tasks WHERE id=7").fetchone()
        return {f["name"]: f for f in json.loads(row[0] or "[]")}

    def _raw(self, conn):
        return conn.execute(
            "SELECT custom_fields FROM autopilot_tasks WHERE id=7").fetchone()[0]

    def test_blank_secret_preserves_old_value(self, env):
        conn, ap, user = env
        ap.update_task(7, ap.UpdateTaskBody(custom_fields=[
            {"name": "SCAN_BRANCH", "value": "dev"},
            {"name": "GITCODE_REPORTS_TOKEN", "value": "", "is_secret": True},
        ]), user)
        stored = self._fields(conn)
        assert stored["SCAN_BRANCH"]["value"] == "dev"
        assert stored["GITCODE_REPORTS_TOKEN"]["value"] == "old-secret"

    def test_masked_placeholder_preserves_old_value(self, env):
        conn, ap, user = env
        ap.update_task(7, ap.UpdateTaskBody(custom_fields=[
            {"name": "GITCODE_REPORTS_TOKEN", "value": "********",
             "is_secret": True, "keep_value": True},
        ]), user)
        stored = self._fields(conn)
        assert stored["GITCODE_REPORTS_TOKEN"]["value"] == "old-secret"
        assert "keep_value" not in stored["GITCODE_REPORTS_TOKEN"]

    def test_new_secret_value_overwrites(self, env):
        conn, ap, user = env
        ap.update_task(7, ap.UpdateTaskBody(custom_fields=[
            {"name": "GITCODE_REPORTS_TOKEN", "value": "new-secret",
             "is_secret": True},
        ]), user)
        assert self._fields(conn)["GITCODE_REPORTS_TOKEN"]["value"] == "new-secret"

    def test_preserved_secret_survives_roundtrip_to_injection(self, env, monkeypatch,
                                                              tmp_path):
        """原始丢失回归：更新时密文占位被清空 → 注入链路拿到空值表现为未注入。"""
        conn, ap, user = env
        ap.update_task(7, ap.UpdateTaskBody(custom_fields=[
            {"name": "SCAN_BRANCH", "value": "dev"},
            {"name": "GITCODE_REPORTS_TOKEN", "value": "", "is_secret": True},
        ]), user)
        from src.domains.runtime.engine import scheduler

        captured = _patch_autopilot_deps(monkeypatch, tmp_path)
        task = {"id": 7, "skill_name": "notice-pr",
                "custom_fields": self._raw(conn)}
        scheduler._execute_autopilot_agent(REPO_KEY, task, 54560002)
        assert captured["env_extra"]["SCAN_BRANCH"] == "dev"
        assert captured["env_extra"]["GITCODE_REPORTS_TOKEN"] == "old-secret"


class _Conn:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return self

    def execute(self, *_a, **_k):
        return self

    def fetchone(self):
        return self._row


def _fake_read_cursor(row):
    """runtime 域读连接伪桩（归域后 _audit 走 _dbreg.read_cursor_for）。"""
    import contextlib

    @contextlib.contextmanager
    def _rc(_domain):
        yield _Conn(row)

    return _rc


class TestEnvAuditEndpoint:

    def _patch_runtime(self, monkeypatch, rt, env):
        import src.api.session_store as store

        row = (REPO_KEY, "5456", "coding", json.dumps(env))
        monkeypatch.setattr(rt._dbreg, "read_cursor_for",
                            _fake_read_cursor(row), raising=True)
        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)
        # 场景任务默认无 autopilot 关联，隔离 DB 探测；关联场景用例再覆盖。
        monkeypatch.setattr(rt, "_load_autopilot_custom_fields",
                            lambda _tid, _iid="": ([], False), raising=True)
        monkeypatch.setattr(store, "get_scene_advanced_options", lambda *a, **k: {
            "custom_fields": [
                {"name": "PLAIN_FLAG", "value": "on"},
                {"name": "REPORT_TOKEN", "value": "x", "is_secret": True},
                {"name": "LOST_TOKEN", "value": "x", "is_secret": True},
            ],
        })
        return store

    def test_endpoint_returns_reason_codes_without_values(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456",
               "PLAIN_FLAG": "on", "REPORT_TOKEN": "super-secret"}
        self._patch_runtime(monkeypatch, rt, env)

        out = rt.runtime_task_env_audit("t5456", fields="REPORT_TOKEN,EXPECTED_TOKEN",
                                        credential_id=1)
        by_name = {a["name"]: a for a in out["custom_fields"]}
        assert by_name["REPORT_TOKEN"]["status"] == FIELD_STATUS_INJECTED
        assert by_name["EXPECTED_TOKEN"]["status"] == FIELD_STATUS_NOT_CONFIGURED
        assert by_name["EXPECTED_TOKEN"]["reason_code"] == \
            SCENE_CUSTOM_FIELD_NOT_CONFIGURED
        assert out["injection_lost"] == []
        dumped = json.dumps(out, ensure_ascii=False)
        assert "super-secret" not in dumped, "自查不得回传字段值"
        assert "EXPECTED_TOKEN" in dumped

    def test_endpoint_reports_configured_but_lost(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456", "PLAIN_FLAG": "on"}
        self._patch_runtime(monkeypatch, rt, env)

        out = rt.runtime_task_env_audit("t5456", fields="REPORT_TOKEN",
                                        credential_id=1)
        assert out["injection_lost"] == ["REPORT_TOKEN"]
        assert out["custom_fields"][0]["reason_code"] == \
            SCENE_CUSTOM_FIELD_INJECTION_LOST
        assert "x" not in json.dumps(out["custom_fields"], ensure_ascii=False)

    def test_endpoint_does_not_report_scope_excluded_as_lost(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456", "PLAIN_FLAG": "on"}
        self._patch_runtime(monkeypatch, rt, env)
        import src.api.session_store as store
        monkeypatch.setattr(store, "get_scene_advanced_options", lambda *a, **k: {
            "custom_fields": [
                {"name": "QA_TOKEN", "value": "x", "scope": ["qa"]},
                {"name": "PLAIN_FLAG", "value": "on", "scope": ["all"]},
            ],
        })

        out = rt.runtime_task_env_audit("t5456", fields="QA_TOKEN,PLAIN_FLAG",
                                        credential_id=1)
        assert out["injection_lost"] == []
        assert out["scope_excluded"] == ["QA_TOKEN"]
        assert out["injected"] == ["PLAIN_FLAG"]

    def test_endpoint_treats_empty_injected_value_as_not_lost(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456", "EMPTY_FLAG": ""}
        self._patch_runtime(monkeypatch, rt, env)
        import src.api.session_store as store
        monkeypatch.setattr(store, "get_scene_advanced_options", lambda *a, **k: {
            "custom_fields": [{"name": "EMPTY_FLAG", "value": ""}],
        })

        out = rt.runtime_task_env_audit("t5456", fields="EMPTY_FLAG", credential_id=1)
        assert out["injection_lost"] == []
        assert out["injected_empty"] == ["EMPTY_FLAG"]

    def test_endpoint_marks_configured_unknown_on_env_decrypt_failure(self, monkeypatch):
        """env 解密失败只回 {}：不得把已配置字段误报 injection_lost（Spec-High）。"""
        import src.domains.runtime.engine.env_extra_security as sec
        import src.domains.runtime.routes.runtime as rt

        self._patch_runtime(monkeypatch, rt, {})
        monkeypatch.setattr(sec, "decrypt_env_extra_with_status",
                            lambda *a, **k: ({}, sec.ENV_EXTRA_KEY_UNKNOWN),
                            raising=True)

        out = rt.runtime_task_env_audit(
            "t5456", fields="REPORT_TOKEN,LOST_TOKEN", credential_id=1)
        assert out["degraded"] is True
        assert "env_decrypt_unavailable" in out["degraded_reasons"]
        assert out["injection_lost"] == []
        assert set(out["unknown"]) == {"REPORT_TOKEN", "LOST_TOKEN"}
        assert all(a["reason_code"] == FIELD_STATUS_REASON_AUDIT_UNAVAILABLE
                   for a in out["custom_fields"])

    def test_endpoint_rejects_invalid_or_reserved_configured_names(self, monkeypatch):
        """注入侧跳过的非法/保留名字段，审计侧不得报 injection_lost（Spec-Med）。"""
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456", "PLAIN_FLAG": "on"}
        self._patch_runtime(monkeypatch, rt, env)
        import src.api.session_store as store
        monkeypatch.setattr(store, "get_scene_advanced_options", lambda *a, **k: {
            "custom_fields": [
                {"name": "report_token", "value": "x"},
                {"name": "GRAPE_SESSION_TOKEN", "value": "x"},
                {"name": "LOST_TOKEN", "value": "x", "is_secret": True},
            ],
        })

        out = rt.runtime_task_env_audit(
            "t5456", fields="report_token,GRAPE_SESSION_TOKEN,LOST_TOKEN",
            credential_id=1)
        assert set(out["rejected"]) == {"report_token", "GRAPE_SESSION_TOKEN"}
        assert out["injection_lost"] == ["LOST_TOKEN"]

    def test_endpoint_uses_autopilot_task_custom_fields(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.runtime.routes.runtime as rt

        env = {"SCAN_BRANCH": "main", "GITCODE_REPORTS_TOKEN": "super-secret"}
        row = (REPO_KEY, "", "issue", json.dumps(env))
        monkeypatch.setattr(rt._dbreg, "read_cursor_for",
                            _fake_read_cursor(row), raising=True)
        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)
        monkeypatch.setattr(store, "resolve_scene_id", lambda *a, **k: "", raising=True)
        monkeypatch.setattr(rt, "_load_autopilot_custom_fields", lambda _tid, _iid="": ([
            {"name": "SCAN_BRANCH", "value": "main"},
            {"name": "GITCODE_REPORTS_TOKEN", "value": "x", "is_secret": True},
        ], False), raising=True)

        out = rt.runtime_task_env_audit(
            "t5456", fields="SCAN_BRANCH,GITCODE_REPORTS_TOKEN", credential_id=1)
        assert out["not_configured"] == []
        assert out["injection_lost"] == []
        assert out["injected"] == ["SCAN_BRANCH", "GITCODE_REPORTS_TOKEN"]
        assert "super-secret" not in json.dumps(out["custom_fields"], ensure_ascii=False)

    def test_endpoint_requires_explicit_fields(self, monkeypatch):
        from fastapi import HTTPException

        import src.domains.runtime.routes.runtime as rt

        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)
        with pytest.raises(HTTPException) as exc:
            rt.runtime_task_env_audit("t5456", fields="", credential_id=1)
        assert exc.value.status_code == 400

    def test_endpoint_prefers_task_side_config_for_historical_autopilot(self, monkeypatch):
        """历史 autopilot 行 issue_id 非合成键：有关联 agent_task_id 时任务侧权威。"""
        import src.domains.runtime.routes.runtime as rt

        env = {"GRAPE_SCENE_ID": "scene-5456", "REPORT_TOKEN": "super-secret"}
        self._patch_runtime(monkeypatch, rt, env)
        # 默认场景回退解析出非空 scene_fields；任务侧关联配置必须覆盖它。
        monkeypatch.setattr(rt, "_load_autopilot_custom_fields",
                            lambda _tid, _iid="": ([
                                {"name": "REPORT_TOKEN", "value": "x",
                                 "is_secret": True}], False), raising=True)

        out = rt.runtime_task_env_audit(
            "t5456", fields="REPORT_TOKEN,LOST_TOKEN", credential_id=1)
        by_name = {a["name"]: a for a in out["custom_fields"]}
        assert out["source"] == "autopilot"
        assert by_name["REPORT_TOKEN"]["status"] == FIELD_STATUS_INJECTED
        assert by_name["LOST_TOKEN"]["status"] == FIELD_STATUS_NOT_CONFIGURED
        assert out["injection_lost"] == []


class TestTerminalEnvAudit:
    """QA 复审 Spec-Low(test)：失败/非 0 收尾必须回传 env_audit。"""

    def _patch_service(self, monkeypatch, rt):
        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)
        monkeypatch.setattr(rt.service, "get_task", lambda tid: {"id": tid}, raising=True)
        monkeypatch.setattr(rt.service, "set_task_signal", lambda *a, **k: None,
                            raising=True)
        monkeypatch.setattr(rt.service, "finalize_by_stream_end", lambda *a, **k: None,
                            raising=True)
        monkeypatch.setattr(rt.service, "fail_task", lambda *a, **k: None,
                            raising=True)

    def test_complete_nonzero_returns_env_audit(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        self._patch_service(monkeypatch, rt)
        monkeypatch.setattr(rt, "_task_env_injection_diagnostic",
                            lambda *a, **k: {"fields": ["LOST_TOKEN"],
                                             "reason_code":
                                             SCENE_CUSTOM_FIELD_INJECTION_LOST},
                            raising=True)
        out = rt.runtime_task_complete(
            "t5456", rt.CompleteBody(exit_code=1), credential_id=1)
        assert out["status"] == "completed"
        assert out["env_audit"]["fields"] == ["LOST_TOKEN"]

    def test_complete_zero_skips_env_audit(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        self._patch_service(monkeypatch, rt)

        def _boom(*_a, **_k):
            raise AssertionError("exit_code=0 不应触发注入诊断")
        monkeypatch.setattr(rt, "_task_env_injection_diagnostic", _boom, raising=True)
        out = rt.runtime_task_complete(
            "t5456", rt.CompleteBody(exit_code=0), credential_id=1)
        assert out["status"] == "completed"
        assert "env_audit" not in out

    def test_fail_returns_env_audit(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt

        self._patch_service(monkeypatch, rt)
        monkeypatch.setattr(rt, "_task_env_injection_diagnostic",
                            lambda *a, **k: {"fields": ["LOST_TOKEN"],
                                             "reason_code":
                                             SCENE_CUSTOM_FIELD_INJECTION_LOST},
                            raising=True)
        out = rt.runtime_task_fail(
            "t5456", rt.FailBody(exit_code=-1), credential_id=1)
        assert out["status"] == "failed"
        assert out["env_audit"]["fields"] == ["LOST_TOKEN"]


class TestAutopilotProvenance:
    """QA 复审 Spec-High：autopilot 来源解析不得依赖 agent_task_id 回写/默认场景回退。"""

    def test_issue_ref_round_trips_task_id(self):
        from src.domains.runtime.engine import scheduler
        from src.kernel.issue_ident import autopilot_task_id_from_issue_ref

        for task_id in (1, 26, 27, 5456):
            ref = scheduler._autopilot_issue_ref(task_id)
            assert autopilot_task_id_from_issue_ref(ref) == task_id
        assert autopilot_task_id_from_issue_ref("5456") == 0
        assert autopilot_task_id_from_issue_ref("autopilot-") == 0

    def test_load_does_not_depend_on_agent_task_id_writeback(self, monkeypatch):
        """direct 历史行 agent_task_id 为空也不影响：直接由合成 issue 键还原。"""
        import src.domains.mgmt.public as mgmt_public
        import src.domains.runtime.routes.runtime as rt

        monkeypatch.setattr(mgmt_public, "autopilot_task_custom_fields_any",
                            lambda tid: json.dumps([
                                {"name": "GITCODE_REPORTS_TOKEN",
                                 "value": "x", "is_secret": True}]),
                            raising=True)

        def _boom(*_a, **_k):
            raise AssertionError("不应依赖 autopilot_executions 回查")
        monkeypatch.setattr(rt._dbreg, "read_cursor_for", _boom, raising=True)

        fields, degraded = rt._load_autopilot_custom_fields("t-direct", "autopilot-a")
        assert degraded is False
        assert fields == [{"name": "GITCODE_REPORTS_TOKEN", "value": "x",
                           "is_secret": True}]

    def test_endpoint_ignores_default_scene_fallback_for_autopilot(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.mgmt.public as mgmt_public
        import src.domains.runtime.routes.runtime as rt

        env = {"GITCODE_REPORTS_TOKEN": "super-secret"}
        row = (REPO_KEY, "autopilot-a", "issue", json.dumps(env))
        monkeypatch.setattr(rt._dbreg, "read_cursor_for",
                            _fake_read_cursor(row), raising=True)
        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)
        # 默认场景回退若被调用会返回非空 scene_fields：必须被 autopilot 来源短路。
        def _fail_resolve(*_a, **_k):
            raise AssertionError("autopilot 任务不应走默认场景回退")
        monkeypatch.setattr(store, "resolve_scene_id", _fail_resolve, raising=True)
        monkeypatch.setattr(mgmt_public, "autopilot_task_custom_fields_any",
                            lambda tid: json.dumps([
                                {"name": "GITCODE_REPORTS_TOKEN",
                                 "value": "x", "is_secret": True}]),
                            raising=True)

        out = rt.runtime_task_env_audit(
            "t5456", fields="GITCODE_REPORTS_TOKEN", credential_id=1)
        assert out["source"] == "autopilot"
        assert out["scene_id"] == ""
        assert out["not_configured"] == []
        assert out["injection_lost"] == []
        assert out["injected"] == ["GITCODE_REPORTS_TOKEN"]
        assert "super-secret" not in json.dumps(out, ensure_ascii=False)

    def test_endpoint_marks_unknown_when_task_config_read_fails(self, monkeypatch):
        import src.domains.mgmt.public as mgmt_public
        import src.domains.runtime.routes.runtime as rt

        env = {"EXPECTED_TOKEN": "x"}
        row = (REPO_KEY, "autopilot-a", "issue", json.dumps(env))
        monkeypatch.setattr(rt._dbreg, "read_cursor_for",
                            _fake_read_cursor(row), raising=True)
        monkeypatch.setattr(rt, "ensure_task_access", lambda *a, **k: None, raising=True)

        def _boom(_tid):
            raise sqlite3.OperationalError("db down")
        monkeypatch.setattr(mgmt_public, "autopilot_task_custom_fields_any",
                            _boom, raising=True)

        out = rt.runtime_task_env_audit(
            "t5456", fields="EXPECTED_TOKEN", credential_id=1)
        assert out["degraded"] is True
        assert "autopilot_config_unavailable" in out["degraded_reasons"]
        assert out["unknown"] == ["EXPECTED_TOKEN"]
        assert out["not_configured"] == []
        assert out["custom_fields"][0]["reason_code"] == \
            "custom_field_audit_unavailable"


def test_direct_mode_persists_agent_task_id(monkeypatch):
    from src.domains.runtime.engine import scheduler

    captured = {}
    monkeypatch.setattr(scheduler, "_skip_autopilot_for_takeover",
                        lambda *a, **k: False)
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "_create_direct_task",
                        lambda *a, **k: "t-direct", raising=True)
    monkeypatch.setattr(scheduler, "_persist_execution_agent_task_id",
                        lambda exec_id, task_id: captured.update(
                            {"exec_id": exec_id, "task_id": task_id}))
    monkeypatch.setattr(scheduler, "_finalize_autopilot_task",
                        lambda *a, **k: None)
    monkeypatch.setattr(scheduler, "_update_execution_result",
                        lambda *a, **k: None)

    class _Usage:
        def start(self):
            pass

        def feed(self, *_a, **_k):
            pass

        def finish(self, **_k):
            pass

    import src.domains.insight.public as insight_public
    monkeypatch.setattr(insight_public, "master_usage_for_task",
                        lambda *a, **k: _Usage())
    from src.domains.runtime.engine import executor
    monkeypatch.setattr(executor, "stream_devops_agent",
                        lambda *a, **k: iter([("done", {"exit_code": 0, "text": "ok"})]))
    import src.domains.runtime.engine.session_tmpdir as tmpdir
    monkeypatch.setattr(tmpdir, "ensure_session_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr(tmpdir, "cleanup_session_tmpdir", lambda *a, **k: None)

    scheduler._execute_autopilot_direct(
        REPO_KEY, {"id": 1}, 900000001, "issue", "notice-pr", 1, "", "inst-1",
        "/tmp", "prompt", "", "Issue Agent", {}, "octo/repo", evt={})
    assert captured == {"exec_id": 900000001, "task_id": "t-direct"}
