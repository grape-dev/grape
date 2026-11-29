"""Issue #4358 契约测试：免鉴权 `/api/health` 的 version / code_version / capabilities。

三条契约钉死在这里：
1. **握手前可判定**：无 Authorization 的 `GET /api/health` 返回 200，带上
   `version`（= `CONTRACT_VERSION`，与 loopback `/health` 同源）、`code_version`
   （= `current_code_version()`）、`capabilities`（`list[str]`）；
2. **如实自报**：能力真值只能来自注册表谓词——谓词 true → 出现，false / 抛异常
   → 不出现；基线代码四项能力均为「未实现 ⇒ 不出现」，禁止为凑验收写死 true；
3. **向后兼容**：现有 10 个字段一个不少、语义不变；新字段不含主机 / 凭据 / 路径。
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import health_capabilities as hc
from src.api.code_version import current_code_version
from src.api.contract_versioning import CONTRACT_VERSION
from src.api.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 现有字段（Issue #4358 前 /api/health 的全部响应面），本单只新增不修改。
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

#: Issue 原文要求至少声明这四项能力（对外契约名，改名须走契约版本流程）。
REQUIRED_CAPABILITIES = ("takeover_bundle.v2", "skills.multi", "next_seq", "review.decide")

#: 能力名对外形态：不含 `/`、`:`、`@` 等路径 / 主机 / 凭据分隔符。
_CAPABILITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_.]*$")

#: `"version": "2.3.0a1"` / `version = "2.3.0a1"` 这类硬编码契约版本字面量。
_VERSION_LITERAL_RE = re.compile(
    r'(?<![a-zA-Z_])(?:\"version\"\s*:\s*|version\s*=\s*)\"2\.[0-9]+\.[0-9]+[a-z0-9]*\"'
)


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(scope="module")
def health_payload(client):
    """不带任何鉴权头打一次：端点必须免鉴权。"""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    return resp.json()


# --------------------------------------------------------------------------
# 1) 字段存在性 / 类型 / 免鉴权
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# 2) 注册表：四项能力已登记，基线如实为「不出现」
# --------------------------------------------------------------------------

def test_registry_declares_required_capabilities():
    missing = [name for name in REQUIRED_CAPABILITIES if name not in hc.CAPABILITIES]
    assert missing == [], f"注册表未声明对外能力名：{missing}"
    for name in REQUIRED_CAPABILITIES:
        assert callable(hc.CAPABILITIES[name]), f"{name} 的谓词必须可调用"


def test_baseline_reports_no_unimplemented_capability(health_payload):
    """基线代码四项能力均无实现落点 ⇒ capabilities 必须为空。

    能力实装后此断言会变红——那是**契约变更**，须连同本测试一起更新（禁止
    为凑绿把谓词写死 true）。
    """
    # 2026-11-27（#4359 tko_ review_decide 恢复实装）：review.decide 成为真实装能力，
    # 基线即返回它（其余能力仍无实现落点）；这正是「能力实装后连同测试一起更新」。
    assert hc.resolve_capabilities() == ["review.decide"]
    assert health_payload["capabilities"] == ["review.decide"]


# --------------------------------------------------------------------------
# 3) 逐能力开关：true → 出现；false / 抛异常 → 不出现
# --------------------------------------------------------------------------

@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_appears_when_predicate_is_true(monkeypatch, client, capability):
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: True)
    # review.decide 为真实装能力（#4359 恢复 tko_ review_decide），不受本用例 monkeypatch
    # 影响、恒在返回中；expected 按注册表顺序构造。
    expected = [capability] if capability == "review.decide" else [capability, "review.decide"]
    assert hc.resolve_capabilities() == expected
    assert client.get("/api/health").json()["capabilities"] == expected


@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_absent_when_predicate_is_false(monkeypatch, client, capability):
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: False)
    # review.decide 为真实装能力（#4359），monkeypatch 关不掉它——只在关其它能力时验证它仍在
    expected = [] if capability == "review.decide" else ["review.decide"]
    assert hc.resolve_capabilities() == expected
    assert client.get("/api/health").json()["capabilities"] == expected


def _raise(_name):
    raise RuntimeError("predicate blew up")


@pytest.mark.parametrize("capability", REQUIRED_CAPABILITIES)
def test_capability_absent_when_predicate_raises(monkeypatch, client, capability):
    """谓词异常按「未实现」处理：health 不得 500，也不得谎报支持。"""
    monkeypatch.setitem(hc.CAPABILITIES, capability, lambda: _raise(capability))
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert capability not in resp.json()["capabilities"]


def test_capabilities_only_reports_true_predicates(monkeypatch):
    """混合真值：只有 true 的能力出现，且保持注册表顺序。"""
    monkeypatch.setitem(hc.CAPABILITIES, "next_seq", lambda: True)
    monkeypatch.setitem(hc.CAPABILITIES, "review.decide", lambda: True)
    expected = [name for name in hc.CAPABILITIES if name in ("next_seq", "review.decide")]
    assert hc.resolve_capabilities() == expected


# --------------------------------------------------------------------------
# 4) 落点契约：谓词指向真实实现落点——落点出现即翻转，注册表一个字不改
# --------------------------------------------------------------------------

def test_bundle_capabilities_flip_on_bundle_contract_declaration(monkeypatch):
    """bundle 构建方声明 schema 版本 / 技能模型后，两项 bundle 能力自动成立。"""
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
    """review 决策端点对 takeover 会话开放后（同批 #4359 落点），能力自动成立。"""
    from src.domains.runtime.routes import issues as issues_routes

    # 2026-11-27（#4359 恢复后的真实形态）：探测走两条授权链落点——
    # _takeover_review_context 或 _session_devops_issue(allow_takeover_review=...)。
    # 拆掉 helper 签名参数（并移除 context helper）才 False；恢复任一即 True。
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
    """任务路由声明 seq 预取端点后，next_seq 能力自动成立。"""
    from src.domains.runtime.routes import runtime as runtime_routes

    assert hc._next_seq() is False

    original = list(runtime_routes.router.routes)

    class _StubRoute:
        path = "/api/runtime/tasks/{task_id}/next-seq"
        operation_id = "runtime_tasks_next_seq"

    monkeypatch.setattr(runtime_routes.router, "routes", original + [_StubRoute()])
    assert hc._next_seq() is True


# --------------------------------------------------------------------------
# 5) 无硬编码：handler / 注册表不得复制契约版本字面量
# --------------------------------------------------------------------------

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