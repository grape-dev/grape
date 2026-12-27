"""Issue #6890：派发期变量声明 → 注入 → 校验 → 审计。

覆盖 Spec 的四类变量与缺变量显式提示：
- 部署业务变量按场景声明/仓库身份派生，无法派生的落 ``DEPLOY_ENV_MISSING``；
- 组织上下文 ``ORG_ID``/``GRAPE_ORG_ID``/``ORG_ISSUE_NUMBER`` 成对注入，缺半置 ``ORG_ID_MISSING``；
- ``ai_models.image`` 的 url/model/key 按声明组装，缺组件显式标记且审计不含值；
- ``GRAPE_PYTHON`` 注入前校验存在且可执行，不可用回退系统 python3 或置 ``GRAPE_PYTHON_UNAVAILABLE``；
- 审计随任务快照返回，任务详情可直接展示缺失清单；未声明的普通场景零回归。
"""
from __future__ import annotations

import json
import sys

import pytest
from fastapi.testclient import TestClient

from src.domains.runtime.pipeline import dispatch_env_declaration as ded
from src.domains.runtime.pipeline import event_pipeline as ep
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/demo-app"


def test_deploy_variables_derived_and_missing_flagged():
    env: dict = {}
    fields = [
        {"name": "DEPLOY_SERVER_IP", "value": "203.0.113.10"},
        {"name": "DEPLOY_SERVER_PORT", "value": "22"},
    ]
    records = ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="sre",
        custom_fields=fields)

    assert env["DEPLOY_APP_NAME"] == "demo-app"
    assert env["ARTIFACT_SOURCE"] == "git"
    assert env["GIT_REPO_URL"].endswith("owner/demo-app.git")
    missing = env["DEPLOY_ENV_MISSING"].split(",")
    assert "OUTPUT_DIR" in missing
    assert "DEPLOY_PATH" in missing
    assert "BUILD_COMMAND" in missing
    assert {r["name"] for r in records if r["status"] == "not_configured"} >= {
        "OUTPUT_DIR", "DEPLOY_PATH", "BUILD_COMMAND"}


def test_deploy_declared_values_are_not_overwritten():
    env = {"DEPLOY_APP_NAME": "declared-app", "BUILD_COMMAND": "make all"}
    ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="sre",
        custom_fields=[])
    assert env["DEPLOY_APP_NAME"] == "declared-app"
    assert env["BUILD_COMMAND"] == "make all"
    missing = env["DEPLOY_ENV_MISSING"].split(",")
    assert "DEPLOY_APP_NAME" not in missing
    assert "BUILD_COMMAND" not in missing


def test_undeclared_non_deploy_task_untouched():
    env: dict = {}
    records = ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="coding",
        custom_fields=[])
    assert env == {}
    assert records == []


def test_org_pair_injected_and_missing_flagged():
    env: dict = {}
    records = ded.apply_org_env(env, org_scoped=True, org_id="42", issue_number="#6890")
    assert env["ORG_ID"] == "42"
    assert env["GRAPE_ORG_ID"] == "42"
    assert env["ORG_ISSUE_NUMBER"] == "6890"
    assert "ORG_ID_MISSING" not in env
    assert "ORG_ISSUE_NUMBER_MISSING" not in env
    assert {r["name"] for r in records} == {"ORG_ID", "GRAPE_ORG_ID", "ORG_ISSUE_NUMBER"}

    broken: dict = {}
    records = ded.apply_org_env(broken, org_scoped=True, org_id="", issue_number="")
    assert broken["ORG_ID_MISSING"] == "1"
    assert broken["ORG_ISSUE_NUMBER_MISSING"] == "1"
    assert "ORG_ID" not in broken
    assert {r["name"] for r in records if r["status"] == "not_configured"} == {
        "ORG_ID", "GRAPE_ORG_ID", "ORG_ISSUE_NUMBER"}


def test_org_without_issue_number_does_not_flag_org_id_missing():
    env: dict = {}
    records = ded.apply_org_env(env, org_scoped=True, org_id="42", issue_number="")
    assert env["ORG_ID"] == "42"
    assert "ORG_ID_MISSING" not in env
    assert env["ORG_ISSUE_NUMBER_MISSING"] == "1"
    assert {r["name"] for r in records if r["status"] == "not_configured"} == {
        "ORG_ISSUE_NUMBER"}


def test_org_not_scoped_untouched():
    env: dict = {}
    assert ded.apply_org_env(env, org_scoped=False, org_id="42", issue_number="6890") == []
    assert env == {}


def test_model_image_composed_and_secret_audit_has_no_value():
    fields = [
        {"name": "AI_MODELS_IMAGE_URL", "value": "https://model.example/v1"},
        {"name": "AI_MODELS_IMAGE_KEY", "value": "sk-plain-secret", "is_secret": True},
    ]
    env = {
        "AI_MODELS_IMAGE_URL": "https://model.example/v1",
        "AI_MODELS_IMAGE_KEY": "sk-plain-secret",
    }
    records = ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="coding",
        custom_fields=fields)

    # 组件按声明组装成模型类技能读取的 ai_models.image 配置；未声明的组件不记缺失。
    assert env["AI_MODELS_IMAGE_URL"] == "https://model.example/v1"
    image = json.loads(env["AI_MODELS"])["image"]
    assert image["url"] == "https://model.example/v1"
    assert image["key"] == "sk-plain-secret"
    assert "model" not in image
    assert "AI_MODELS_IMAGE_MISSING" not in env
    key_record = next(r for r in records if r["name"] == "AI_MODELS_IMAGE_KEY")
    assert key_record["is_secret"] is True
    # 审计只记变量名/状态，不落密钥值。
    assert "sk-plain-secret" not in json.dumps(records)


def test_model_undeclared_key_is_not_flagged_missing():
    fields = [
        {"name": "AI_MODELS_IMAGE_URL", "value": "https://model.example/v1"},
        {"name": "AI_MODELS_IMAGE_MODEL", "value": "gpt-4o"},
    ]
    env = {
        "AI_MODELS_IMAGE_URL": "https://model.example/v1",
        "AI_MODELS_IMAGE_MODEL": "gpt-4o",
    }
    records = ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="coding",
        custom_fields=fields)

    image = json.loads(env["AI_MODELS"])["image"]
    assert image == {"url": "https://model.example/v1", "model": "gpt-4o"}
    assert "key" not in image
    assert "AI_MODELS_IMAGE_MISSING" not in env
    assert all(r["name"] != "AI_MODELS_IMAGE_KEY" for r in records)


def test_model_declared_key_without_value_is_flagged_missing():
    fields = [{"name": "AI_MODELS_IMAGE_KEY", "value": "", "is_secret": True}]
    env: dict = {}
    records = ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="coding",
        custom_fields=fields)

    assert env["AI_MODELS_IMAGE_MISSING"] == "AI_MODELS_IMAGE_KEY"
    key_record = next(r for r in records if r["name"] == "AI_MODELS_IMAGE_KEY")
    assert key_record["status"] == "not_configured"
    assert key_record["is_secret"] is True


def test_model_merge_preserves_existing_ai_models_entries():
    fields = [{"name": "AI_MODELS_IMAGE_URL", "value": "https://model.example/v1"}]
    env = {
        "AI_MODELS_IMAGE_URL": "https://model.example/v1",
        "AI_MODELS": json.dumps({
            "image": {"url": "https://old.example/v1"},
            "chat": {"model": "gpt-4o"},
        }),
    }
    ded.apply_dispatch_env_declarations(
        env, repo_key=REPO_KEY, agent_type="coding", custom_fields=fields)
    composed = json.loads(env["AI_MODELS"])
    assert composed["chat"] == {"model": "gpt-4o"}
    assert composed["image"]["url"] == "https://model.example/v1"


def test_audit_appends_and_parses_without_values():
    env: dict = {}
    ded.append_dispatch_env_audit(env, [
        {"name": "DEPLOY_PATH", "group": "deploy", "status": "not_configured",
         "reason_code": "not_derivable_from_repo", "is_secret": False},
    ])
    ded.append_dispatch_env_audit(env, [
        {"name": "ORG_ID", "group": "org", "status": "injected",
         "reason_code": "", "is_secret": False},
    ])
    parsed = ded.parse_dispatch_env_audit(env)
    assert [item["name"] for item in parsed["items"]] == ["DEPLOY_PATH", "ORG_ID"]
    assert parsed["missing"] == ["DEPLOY_PATH"]


def test_interpreter_injected_at_dispatch_without_host_validation(monkeypatch):
    # 派发侧只下发候选路径；存在性留给执行侧（worker/沙箱不一定与派发主机同机）。
    monkeypatch.setattr(ep, "_resolve_task_python", lambda: "/nonexistent/python")
    env: dict = {}
    ep._inject_task_python_env(env, "qa")
    assert env["GRAPE_PYTHON"] == "/nonexistent/python"
    assert ded.parse_dispatch_env_audit(env)["items"][0]["status"] == "injected"


def test_execution_side_interpreter_keeps_existing_override(tmp_path):
    # 执行主机上已存在、可执行且区别于默认解析值的解释器保持不变。
    interpreter = tmp_path / "task-python"
    interpreter.write_text("#!/bin/sh\nexit 0\n")
    interpreter.chmod(0o755)
    candidate = str(interpreter)
    assert candidate != ep.DEFAULT_TASK_PYTHON

    env = {"GRAPE_PYTHON": candidate}
    ded.validate_task_interpreter(env, agent_type="qa")
    assert env["GRAPE_PYTHON"] == candidate
    assert "GRAPE_PYTHON_UNAVAILABLE" not in env


def test_execution_side_interpreter_falls_back_to_usable_python(monkeypatch):
    monkeypatch.setattr(ded.shutil, "which", lambda _n: sys.executable)
    env = {"GRAPE_PYTHON": "/nonexistent/python"}
    ded.validate_task_interpreter(env, agent_type="qa")
    assert ded.validate_interpreter(env["GRAPE_PYTHON"])
    assert "GRAPE_PYTHON_UNAVAILABLE" not in env


def test_execution_side_falls_back_to_sys_executable_when_python3_not_executable(
        monkeypatch):
    # PATH 上的 python3 存在但不可执行，不能因此挡住 sys.executable 这条候选。
    monkeypatch.setattr(ded.shutil, "which", lambda _n: "/nonexistent/python3")
    monkeypatch.setattr(ded, "validate_interpreter",
                        lambda p: str(p) == sys.executable)
    env = {"GRAPE_PYTHON": "/nonexistent/python"}
    ded.validate_task_interpreter(env, agent_type="qa")
    assert env["GRAPE_PYTHON"] == sys.executable
    assert "GRAPE_PYTHON_UNAVAILABLE" not in env


def test_execution_side_interpreter_unavailable_marks_env(monkeypatch):
    monkeypatch.setattr(ded, "validate_interpreter", lambda _p: False)
    monkeypatch.setattr(ded.shutil, "which", lambda _n: "")
    env = {"GRAPE_PYTHON": "/nonexistent/python"}
    ded.validate_task_interpreter(env, agent_type="qa")
    assert "GRAPE_PYTHON" not in env
    assert env["GRAPE_PYTHON_UNAVAILABLE"] == "1"


# ---------- 任务详情快照展示 ----------

_TASK_PREFIX = "t6890-"


def _insert_task(task_id, env_extra):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "account, user_id, repo_key, agent_type, cwd) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, 0, "p", "running", "alice", "u6890-alice",
             REPO_KEY, "sre", "/tmp"),
        )
        c.execute("UPDATE agent_tasks SET env_extra=? WHERE id=?",
                  (json.dumps(env_extra, ensure_ascii=False), task_id))
        db.commit()


@pytest.fixture
def detail_client():
    from src.api.deps import require_no_session_token_or_admin
    from src.api.main import app

    app.dependency_overrides[require_no_session_token_or_admin] = (
        lambda: {"id": "u6890-alice", "username": "alice"})
    yield TestClient(app)
    app.dependency_overrides.pop(require_no_session_token_or_admin, None)


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
        db.commit()


def test_task_detail_returns_dispatch_env_missing(detail_client):
    audit_env: dict = {}
    ded.append_dispatch_env_audit(audit_env, [
        {"name": "BUILD_COMMAND", "group": "deploy", "status": "not_configured",
         "reason_code": "not_derivable_from_repo", "is_secret": False},
    ])
    _insert_task(_TASK_PREFIX + "detail", audit_env)

    r = detail_client.get(f"/api/runtime/tasks/{_TASK_PREFIX}detail/detail")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dispatch_env_missing"] == ["BUILD_COMMAND"]
    assert "dispatch_env_audit" not in body


def test_task_detail_redacts_secret_embedded_in_json_env(detail_client):
    secret = "sk-leak-123"
    image_json = json.dumps({"image": {"url": "https://model.example/v1", "key": secret}})
    _insert_task(_TASK_PREFIX + "redact", {
        "AI_MODELS": image_json,
        "AI_MODELS_IMAGE_KEY": secret,
        "GRAPE_CUSTOM_ENV_ALLOW": json.dumps({"AI_MODELS": image_json}),
    })

    r = detail_client.get(f"/api/runtime/tasks/{_TASK_PREFIX}redact/detail")
    assert r.status_code == 200, r.text
    env_extra = r.json()["env_extra"]

    # 密钥既不能随组件对象（AI_MODELS）也不能随 allow 清单明文出网。
    assert secret not in json.dumps(env_extra, ensure_ascii=False)
    assert env_extra["AI_MODELS_IMAGE_KEY"] == "[REDACTED]"
    composed = json.loads(env_extra["AI_MODELS"])
    assert composed["image"]["key"] == "[REDACTED]"
    assert composed["image"]["url"] == "https://model.example/v1"