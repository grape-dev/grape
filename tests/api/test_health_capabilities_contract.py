
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import health_capabilities as hc
from src.api.code_version import current_code_version
from src.api.contract_versioning import CONTRACT_VERSION
from src.api.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]

EXISTING_FIELDS = (
    "server",
    "server_base_url",
    "server_base_url_configured",
    "server_base_url_warning",
    "browser_callback_url",
    "worker_connect_url",
    "task_business_api_url",
    "url_split_warning",
    "agent_runtime",
    "skill_consistency",
)

REQUIRED_CAPABILITIES = ("takeover_bundle.v2", "skills.multi", "next_seq", "review.decide")

_CAPABILITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_.]*$")

_VERSION_LITERAL_RE = re.compile(
    r'(?<![a-zA-Z_])(?:\"version\"\s*:\s*|version\s*=\s*)\"2\.[0-9]+\.[0-9]+[a-z0-9]*\"'
)


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(scope="module")
def health_payload(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    return resp.json()



def test_health_is_anonymous_and_returns_contract_version(health_payload):
    assert health_payload["version"] == CONTRACT_VERSION, (
        "version 必须与 loopback /health 同源取 CONTRACT_VERSION，不得另立口径"
    )


def test_health_reports_code_version(health_payload):
    assert health_payload["code_version"] == current_code_version()
    assert health_payload["code_version"] != "", "code_version 不得为空串"


def test_health_capabilities_is_list_of_names(health_payload):
    caps = health_payload["capabilities"]
    assert isinstance(caps, list), f"capabilities 必须是 list[str]，实际 {type(caps).__name__}"
    assert all(isinstance(c, str) for c in caps)
    assert len(caps) == len(set(caps)), "capabilities 不得出现重名"
    for name in caps:
        assert _CAPABILITY_NAME_RE.match(name), f"能力名形状越界（疑似泄露路径/主机）：{name}"


def test_existing_fields_are_preserved(health_payload):
    missing = [f for f in EXISTING_FIELDS if f not in health_payload]
    assert missing == [], f"现有字段被删除/改名（只允许新增）：{missing}"
    assert health_payload["server"] == "ok"
    assert isinstance(health_payload["server_base_url_configured"], bool)
    assert isinstance(health_payload["skill_consistency"], dict)


def test_response_leaks_no_host_or_path(health_payload):
    for field in ("code_version",):
        value = health_payload[field]
        assert "/" not in value and "\\" not in value, f"{field} 不得含路径：{value}"
        assert "@" not in value, f"{field} 不得含凭据/账号：{value}"



def test_registry_declares_required_capabilities():
    missing = [name for name in REQUIRED_CAPABILITIES if name not in hc.CAPABILITIES]
    assert missing == [], f"注册表未声明对外能力名：{missing}"
    for name in REQUIRED_CAPABILITIES:
        assert callable(hc.CAPABILITIES[name]), f"{name} 的谓词必须可调用"


def test_baseline_reports_no_unimplemented_capability(health_payload):
    assert hc.resolve_capabilities() == ["review.decide"]
    assert health_payload["capabilities"] == ["review.decide"]



@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_appears_when_predicate_is_true(monkeypatch, client, capability):
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: True)
    expected = [capability] if capability == "review.decide" else [capability, "review.decide"]
    assert hc.resolve_capabilities() == expected
    assert client.get("/api/health").json()["capabilities"] == expected


@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_absent_when_predicate_is_false(monkeypatch, client, capability):
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: False)
    expected = [] if capability == "review.decide" else ["review.decide"]
    assert hc.resolve_capabilities() == expected
    assert client.get("/api/health").json()["capabilities"] == expected


def _raise(_name):
    raise RuntimeError("predicate blew up")


@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_absent_when_predicate_raises(monkeypatch, client, capability):
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: _raise(capability))
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert capability not in resp.json()["capabilities"]


def test_capabilities_only_reports_true_predicates(monkeypatch):
    monkeypatch.setitem(hc.CAPABILITIES, "next_seq", lambda: True)
    monkeypatch.setitem(hc.CAPABILITIES, "review.decide", lambda: True)
    expected = [name for name in hc.CAPABILITIES if name in ("next_seq", "review.decide")]
    assert hc.resolve_capabilities() == expected



def test_bundle_capabilities_flip_on_bundle_contract_declaration(monkeypatch):
    from src.domains.runtime.engine import takeover as bundle_builder

    monkeypatch.setattr(bundle_builder, "BUNDLE_SCHEMA_VERSION", 1, raising=False)
    monkeypatch.setattr(bundle_builder, "BUNDLE_SKILL_MODEL", "single", raising=False)
    assert hc._takeover_bundle_v2() is False
    assert hc._skills_multi() is False

    monkeypatch.setattr(bundle_builder, "BUNDLE_SCHEMA_VERSION", 2, raising=False)
    monkeypatch.setattr(bundle_builder, "BUNDLE_SKILL_MODEL", "multi", raising=False)
    assert hc._takeover_bundle_v2() is True
    assert hc._skills_multi() is True


def test_review_decide_flips_on_takeover_review_authorization(monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes

    import inspect as _inspect
    _orig_helper = issues_routes._session_devops_issue

    def _no_takeover_helper(issue_id, user, allow_takeover_review=False):
        raise AssertionError("helper must not be called in probe")

    monkeypatch.delattr(issues_routes, "_takeover_review_context", raising=False)
    monkeypatch.setattr(issues_routes, "_session_devops_issue",
                        lambda issue_id, user: None, raising=False)
    assert hc._review_decide() is False

    monkeypatch.setattr(issues_routes, "_session_devops_issue",
                        lambda issue_id, user, allow_takeover_review=False: None, raising=False)
    assert hc._review_decide() is True

    monkeypatch.undo()
    monkeypatch.setattr(issues_routes, "_takeover_review_context", lambda user: {}, raising=False)
    assert hc._review_decide() is True


def test_next_seq_flips_on_prefetch_endpoint(monkeypatch):
    from src.domains.runtime.routes import runtime as runtime_routes

    assert hc._next_seq() is False

    original = list(runtime_routes.router.routes)

    class _StubRoute:
        path = "/api/runtime/tasks/{task_id}/next-seq"
        operation_id = "runtime_tasks_next_seq"

    monkeypatch.setattr(runtime_routes.router, "routes", original + [_StubRoute()])
    assert hc._next_seq() is True



def test_no_contract_version_literal_in_health_code():
    targets = (
        REPO_ROOT / "src" / "domains" / "insight" / "routes" / "health.py",
        REPO_ROOT / "src" / "api" / "health_capabilities.py",
    )
    offenders = []
    for path in targets:
        hits = _VERSION_LITERAL_RE.findall(path.read_text(encoding="utf-8"))
        if hits:
            offenders.append(f"{path.name}: {hits}")
    assert offenders == [], "版本号必须取 CONTRACT_VERSION，不得硬编码字面量：" + "; ".join(offenders)
