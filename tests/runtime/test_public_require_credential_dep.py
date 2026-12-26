import hashlib
import os
import sys
import typing

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import public as rt

MARK = "pr1699cred"
TOKEN = "rta_" + MARK + "token123456"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (MARK + "%",))
        except Exception:
            pass
        db.commit()


def _mk_cred(name, token, device="dev-pr1699"):
    from src.kernel.session_manager import db, db_lock
    h = hashlib.sha256(token.encode()).hexdigest()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status)"
                  " VALUES (?,?,?,'global','active')", (h, MARK + name, device))
        db.commit()
        c.execute("SELECT id FROM runtime_credentials WHERE token_hash=?", (h,))
        return int(c.fetchone()[0])


def _app():
    app = FastAPI()

    @app.post("/probe")
    def probe(credential_id: int = Depends(rt.require_credential)):
        return {"credential_id": credential_id}

    return app


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def test_annotation_is_fastapi_request():
    hints = typing.get_type_hints(rt.require_credential)
    assert hints.get("request") is Request, f"request 注解解析为 {hints.get('request')!r}"


def test_dependency_registers_no_query_parameter():
    op = _app().openapi()["paths"]["/probe"]["post"]
    params = op.get("parameters") or []
    query_names = [p.get("name") for p in params if p.get("in") == "query"]
    assert not query_names, f"public 依赖被当成 query 参数解析：{params}"


def test_missing_credential_returns_401_not_422():
    with TestClient(_app()) as cli:
        r = cli.post("/probe")
    assert r.status_code == 401, r.text


def test_invalid_token_returns_401():
    with TestClient(_app()) as cli:
        r = cli.post("/probe", headers={"Authorization": "Bearer rta_notexist" + MARK})
    assert r.status_code == 401, r.text


def test_valid_credential_returns_credential_id():
    cred_id = _mk_cred("w1", TOKEN)
    with TestClient(_app()) as cli:
        r = cli.post("/probe", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert r.json()["credential_id"] == cred_id
