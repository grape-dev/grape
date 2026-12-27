from __future__ import annotations

import pathlib

import pytest

from src.kernel import db_registry
from src.kernel.persistence import engine as eng
from src.domains.mgmt.auth.dispatch_identity import service as svc


@pytest.fixture()
def routed(monkeypatch):
    state = {"lib": True, "current": "runtime", "dsn": "mysql://u:p@h:3306/mgmt_db", "built": []}

    monkeypatch.setattr(db_registry, "lib_enabled", lambda: state["lib"])
    monkeypatch.setattr(db_registry, "current_domain", lambda: state["current"])
    monkeypatch.setattr(db_registry, "dsn_of", lambda d: state["dsn"] if d == "mgmt" else "")
    monkeypatch.setattr(eng, "get_engine", lambda: "MAIN-ENGINE")

    def _create(url, **kw):
        state["built"].append((url, kw))
        return "DOMAIN-ENGINE"

    monkeypatch.setattr("sqlalchemy.create_engine", _create)
    import src.kernel.persistence.engine as _e

    with _e._engine_cache_lock:
        _e._engine_cache.clear()
    return state


def test_s1_single_db_uses_main_engine(routed):
    routed["lib"] = False
    assert eng.get_domain_engine("mgmt") == "MAIN-ENGINE"
    assert routed["built"] == []


def test_s2_mgmt_process_uses_main_engine(routed):
    routed["current"] = "mgmt"
    assert eng.get_domain_engine("mgmt") == "MAIN-ENGINE"


def test_s3_cross_domain_uses_dsn_engine(routed):
    assert eng.get_domain_engine("mgmt") == "DOMAIN-ENGINE"
    assert routed["built"] and "mgmt_db" in routed["built"][0][0]


def test_s4_cross_domain_without_dsn_raises(routed):
    routed["dsn"] = ""
    with pytest.raises(eng.DomainEngineUnavailable) as ei:
        eng.get_domain_engine("mgmt")
    assert ei.value.domain == "mgmt"


def test_s5_contract_degrades_with_single_visible_warning(monkeypatch):
    warnings = []

    class _Log:
        def warning(self, msg, *a):
            warnings.append(msg % a if a else msg)

        def info(self, *a, **k):
            pass

        def debug(self, *a, **k):
            pass

    monkeypatch.setattr(svc, "log", _Log())
    svc._warned_domains.clear()

    import src.domains.mgmt.user.account_session as sess

    def _boom():
        raise eng.DomainEngineUnavailable("mgmt")

    monkeypatch.setattr(sess, "account_session", lambda: (_ for _ in ()).throw(eng.DomainEngineUnavailable("mgmt")))

    assert svc._account_id_by_username("alice") == ""
    assert svc._account_id_by_username("bob") == ""
    assert len(warnings) == 1, warnings
    assert "degraded" in warnings[0]


_KNOWN_RUNTIME_CONTRACT_VIOLATIONS = {
    "issues_center.py",
    "vcs/api_client.py",
    "engine/env_extra_security.py",
    "routes/events.py",
    "routes/issues.py",
    "routes/runtime.py",
}


def test_s6_runtime_only_imports_the_management_contract():
    root = pathlib.Path(__file__).resolve().parents[2] / "src" / "domains" / "runtime"
    offenders = []
    for f in root.rglob("*.py"):
        rel = str(f.relative_to(root))
        for line in f.read_text(encoding="utf-8").splitlines():
            t = line.strip()
            if t.startswith(("from src.domains.mgmt", "import src.domains.mgmt")):
                if "mgmt.public" not in t and "mgmt import public" not in t:
                    offenders.append(rel)
    new = sorted({o for o in offenders if o not in _KNOWN_RUNTIME_CONTRACT_VIOLATIONS})
    assert not new, f"新增跨域直连（应改走 mgmt.public）：{new}"


def test_s6b_our_new_entry_points_use_the_contract_only():
    root = pathlib.Path(__file__).resolve().parents[2] / "src" / "domains" / "runtime"
    for rel in ("pipeline/dispatch_identity.py", "pipeline/event_pipeline.py"):
        text = (root / rel).read_text(encoding="utf-8")
        for line in text.splitlines():
            t = line.strip()
            if t.startswith(("from src.domains.mgmt", "import src.domains.mgmt")):
                assert "mgmt.public" in t or "mgmt import public" in t, f"{rel}: {t}"
