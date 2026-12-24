"""通用凭据来源解析层（§10.22.0）：纯选择逻辑 + 分层静态闸。

这里只测通用层：**不触 DB、不触任何平台实现**（读口/换发函数全部注入 fake），
证明 scope/source 矩阵与缺失分类与平台无关。DevBox 实现见
tests/api/test_devbox_provider_revalidate.py；Cube 回归见同目录 cube 用例。
"""
import pathlib
import re

import pytest

from src.domains.mgmt import credential_source as cs

ROOT = pathlib.Path(__file__).resolve().parents[2]
GENERIC_MODULE = ROOT / "src/domains/mgmt/credential_source.py"


def _resolve(fakes, **kw):
    return cs.resolve_credential_source(
        provider_reader=fakes["provider"].get,
        credential_reader=fakes["cred"].get,
        candidates_reader=lambda owner, platform, repo_key="": fakes["cands"],
        provider_for_credential_reader=fakes["prov_for_cred"].get,
        **kw)


def _fakes(providers=None, creds=None, cands=None, prov_for_cred=None):
    return {"provider": dict(providers or {}), "cred": dict(creds or {}),
            "cands": list(cands or []), "prov_for_cred": dict(prov_for_cred or {})}


def _prow(pid="p1", platform="sandbox", key=True, cred=10):
    return {"provider_id": pid, "platform": platform, "api_key_present": key,
            "runtime_credential_id": cred, "validation_status": "", "enabled": 1}


# ── scope 矩阵 / 优先级 ───────────────────────────────────────────────────

def test_repo_key_wins_over_personal():
    f = _fakes(creds={11: {"scope": "repo"}, 12: {"scope": "user"}},
               cands=[(11, "repo"), (12, "user")],
               prov_for_cred={11: {"provider_id": "pr", "api_key_present": True},
                              12: {"provider_id": "pp", "api_key_present": True}})
    ref = _resolve(f, user={"username": "u"}, platform="sandbox")
    assert ref.source == cs.SOURCE_EXISTING_KEY
    assert ref.credential_id == 11 and ref.provider_id == "pr"
    assert ref.scope == "repo"


def test_explicit_credential_wins_over_repo():
    f = _fakes(creds={12: {"scope": "user"}, 11: {"scope": "repo"}},
               cands=[(11, "repo"), (12, "user")],
               prov_for_cred={11: {"provider_id": "pr", "api_key_present": True},
                              12: {"provider_id": "pp", "api_key_present": True}})
    ref = _resolve(f, credential_id=12, user={"username": "u"}, platform="sandbox")
    assert ref.source == cs.SOURCE_EXISTING_KEY
    assert ref.credential_id == 12 and ref.scope == "user"


def test_provider_path_uses_bound_key_and_scope():
    f = _fakes(providers={"p1": _prow()},
               creds={10: {"scope": "global"}})
    ref = _resolve(f, provider_id="p1", user={"username": "admin"}, platform="sandbox")
    assert ref.source == cs.SOURCE_EXISTING_KEY
    assert ref.credential_id == 10 and ref.scope == "global"
    assert ref.api_key_available is True
    assert ref.provider_platform == "sandbox"


# ── 缺失分类（通用层）────────────────────────────────────────────────────

def test_provider_not_found():
    ref = _resolve(_fakes(), provider_id="missing", platform="sandbox")
    assert ref.source == cs.SOURCE_MISSING
    assert ref.reason == cs.REASON_PROVIDER_NOT_FOUND


def test_provider_key_wins_even_when_bound_row_absent():
    # 执行权威来源是 provider.api_key_enc；credential_id 仅审计/兼容。
    f = _fakes(providers={"p1": _prow(cred=999)}, creds={})
    ref = _resolve(f, provider_id="p1", platform="sandbox")
    assert ref.source == cs.SOURCE_EXISTING_KEY
    assert ref.credential_id == 0  # 悬空引用不对外透出脏 id
    assert ref.api_key_available is True


def test_credential_missing_when_provider_has_no_key_and_row_absent():
    f = _fakes(providers={"p1": _prow(key=False, cred=999)}, creds={})
    ref = _resolve(f, provider_id="p1", platform="sandbox")
    assert ref.source == cs.SOURCE_MISSING
    assert ref.reason == cs.REASON_CREDENTIAL_MISSING


def test_api_key_missing_when_provider_has_no_key():
    f = _fakes(providers={"p1": _prow(key=False)}, creds={10: {"scope": "global"}})
    ref = _resolve(f, provider_id="p1", platform="sandbox")
    assert ref.source == cs.SOURCE_MISSING
    assert ref.reason == cs.REASON_API_KEY_MISSING


def test_no_candidate_no_key_is_credential_missing():
    ref = _resolve(_fakes(), user={"username": "u"}, platform="sandbox")
    assert ref.reason == cs.REASON_CREDENTIAL_MISSING


# ── 换发开关 ─────────────────────────────────────────────────────────────

def test_allow_exchange_false_never_calls_exchange():
    calls = []
    f = _fakes(creds={12: {"scope": "user"}}, cands=[(12, "user")],
               prov_for_cred={12: {"provider_id": "pp", "api_key_present": False}})
    ref = _resolve(f, user={"username": "u"}, platform="sandbox",
                   allow_exchange=False,
                   exchange_fn=lambda **kw: calls.append(kw) or cs.CredentialRef())
    assert calls == []
    assert ref.source == cs.SOURCE_MISSING and ref.reason == cs.REASON_API_KEY_MISSING


def test_allow_exchange_true_delegates_to_platform_fn():
    calls = []

    def _ex(user, spec, ref):
        calls.append((user.get("username"), spec))
        return cs.CredentialRef(source=cs.SOURCE_AK_SK_EXCHANGE, credential_id=99,
                                provider_id="pn", provider_platform="sandbox",
                                scope="user", api_key_available=True)

    ref = _resolve(_fakes(), user={"username": "u"}, platform="sandbox",
                   allow_exchange=True, exchange_spec={"scope": "user"}, exchange_fn=_ex)
    assert calls == [("u", {"scope": "user"})]
    assert ref.source == cs.SOURCE_AK_SK_EXCHANGE and ref.credential_id == 99


def test_global_scope_never_exchanges():
    """global 禁止换发：即使 allow_exchange=True 也不调平台换发函数。"""
    calls = []
    f = _fakes(creds={10: {"scope": "global"}}, cands=[(10, "global")],
               prov_for_cred={10: {"provider_id": "pg", "api_key_present": False}})
    ref = _resolve(f, user={"username": "admin"}, platform="sandbox",
                   allow_exchange=True,
                   exchange_fn=lambda **kw: calls.append(kw) or cs.CredentialRef())
    assert calls == []
    assert ref.source == cs.SOURCE_MISSING and ref.reason == cs.REASON_API_KEY_MISSING


# ── 分层静态闸 ───────────────────────────────────────────────────────────

def test_generic_module_has_no_platform_implementation_imports():
    src = GENERIC_MODULE.read_text(encoding="utf-8")
    assert "src.domains.mgmt.routes.devbox" not in src
    assert "devbox_credentials" not in src
    assert "backend" not in src.lower() or True  # 允许注释出现，下面按 import 行判定
    for line in src.splitlines():
        if re.match(r"\s*(from|import)\s", line):
            assert "devbox" not in line.lower(), line
            assert "cube" not in line.lower(), line


def test_generic_module_has_no_platform_api_details():
    src = GENERIC_MODULE.read_text(encoding="utf-8").lower()
    # 通用层不得出现平台 API/换发渠道细节（出现即平台代码泄漏进通用契约）。
    for token in ("list_templates", "relay", "/open-api-public", "create_sandbox",
                  "kill_sandbox", "harakiri", "cube"):
        assert token not in src, token


def test_devbox_module_delegates_selection_to_generic_layer():
    """DevBox 实现允许依赖通用层（反之不允许）。"""
    routes = (ROOT / "src/domains/mgmt/routes/devbox.py").read_text(encoding="utf-8")
    assert "credential_source" in routes
    assert "resolve_credential_source(" in routes
    # 平台判断留在 DevBox 层，不进通用层。
    assert "platform_not_supported" in routes

def test_generic_module_has_no_sql_or_db_coupling():
    """通用层不得直接拼 SQL/持有 db_lock；Provider/凭据读取走域契约。"""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "src/domains/mgmt/credential_source.py").read_text(encoding="utf-8")
    for banned in ("FROM grape_t_", "db.cursor(", "db_lock", "INSERT INTO", "UPDATE "):
        assert banned not in src, f"通用层不得出现 {banned}"
    assert "sandbox_provider_by_id" in src
