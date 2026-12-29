import os
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient


@contextmanager
def _client(meta_values, trusted=None):
    import src.api.middleware as middleware
    import src.domains.mgmt.user.db as db_mod
    import src.kernel.auth_sdk.jwt_utils as jwt_mod

    writes = {}
    middleware._reset_meta_url_cache()
    app = FastAPI()

    @app.get("/api/anything")
    def _anything():
        return {"ok": True}

    middleware.install_request_middleware(app)

    env_patch = patch.dict(
        os.environ,
        {"TRUSTED_HOSTS": trusted} if trusted else {},
        clear=False,
    )
    with env_patch:
        if not trusted:
            os.environ.pop("TRUSTED_HOSTS", None)
        with patch.object(
            db_mod, "get_meta_value",
            side_effect=lambda k, _m=meta_values: _m.get(k, ""),
        ), patch.object(
            db_mod, "set_meta_value",
            side_effect=lambda k, v, _w=writes: _w.__setitem__(k, v),
        ), patch.object(
            jwt_mod, "verify_access_token", return_value={"sub": 1},
        ):
            yield TestClient(app), writes


def _get(client, host, proto="https", forwarded_host=""):
    headers = {
        "Host": host,
        "X-Forwarded-Proto": proto,
        "Authorization": "Bearer token",
    }
    if forwarded_host:
        headers["X-Forwarded-Host"] = forwarded_host
    return client.get("/api/anything", headers=headers)


def test_no_trusted_hosts_does_not_persist_global_urls():
    with _client({}, trusted=None) as (client, writes):
        resp = _get(client, "evil.example.com", proto="https")
        assert resp.status_code == 200
        assert writes == {}


def test_trusted_host_persists_global_urls():
    with _client({}, trusted="workspace.example.com") as (client, writes):
        resp = _get(client, "workspace.example.com", proto="https")
        assert resp.status_code == 200
        assert writes["webhook_url"] == "https://workspace.example.com/webhook/gitcode"
        assert writes["server_base_url"] == "https://workspace.example.com"


def test_forwarded_host_whitelisted_persists_server_base():
    with _client({}, trusted="workspace.example.com") as (client, writes):
        resp = _get(
            client,
            "127.0.0.1:3000",
            proto="https",
            forwarded_host="workspace.example.com",
        )
        assert resp.status_code == 200
        assert writes["server_base_url"] == "https://workspace.example.com"


def test_unlisted_and_malformed_hosts_do_not_persist():
    for host in ("evil.example.com", "workspace.example.com@evil.com",
                 "workspace.example.com/path", "workspace.example.com:bad"):
        with _client({}, trusted="workspace.example.com") as (client, writes):
            resp = _get(client, host, proto="https")
            assert resp.status_code == 200
            assert writes == {}, host


def test_invalid_proto_does_not_persist():
    with _client({}, trusted="workspace.example.com") as (client, writes):
        resp = _get(client, "workspace.example.com", proto="ftp")
        assert resp.status_code == 200
        assert writes == {}


def test_existing_non_local_urls_not_overwritten():
    meta = {
        "webhook_url": "https://configured.example.com/webhook/gitcode",
        "server_base_url": "https://configured.example.com",
    }
    with _client(meta, trusted="workspace.example.com") as (client, writes):
        resp = _get(client, "workspace.example.com", proto="https")
        assert resp.status_code == 200
        assert writes == {}