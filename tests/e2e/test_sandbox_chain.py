import hashlib
import json
import os
import time
import uuid

import pytest
import requests

pytestmark = pytest.mark.skipif(
    os.environ.get("GRAPE_E2E_SANDBOX") != "1",
    reason="sandbox full-chain E2E — set GRAPE_E2E_SANDBOX=1 to run",
)

CTRL = os.environ.get("GRAPE_CONTROLLER", "http://127.0.0.1:8081")
REPO = os.environ.get("GRAPE_REPO", "org/repo")
ADMIN_USER = os.environ.get("GRAPE_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("GRAPE_ADMIN_PASSWORD", "")
CUBE = os.environ.get("GRAPE_CUBE_ENDPOINT", "https://cube.example.com")
WHOST = os.environ.get("GRAPE_WORKER_HOST", "")
WUSER = os.environ.get("GRAPE_WORKER_USER", "root")
WPASSWORD = os.environ.get("GRAPE_WORKER_PASSWORD", "")
REPO_KEY = f"gitcode:{REPO}"
PROBE_TIMEOUT = 900
TASK_TIMEOUT = 900

CRED: dict = {}


def _http(method, path, token=None, body=None, timeout=30):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return requests.request(method, f"{CTRL}{path}", headers=headers,
                            data=json.dumps(body) if body is not None else None,
                            timeout=timeout)


def _ssh(cmd):
    import paramiko
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(WHOST, username=WUSER, password=WPASSWORD, timeout=10)
    _, stdout, stderr = cli.exec_command(cmd, timeout=600)
    out = stdout.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    cli.close()
    assert rc == 0, f"remote cmd failed rc={rc}: {cmd}\n{out[-400:]}"
    return out


def _wait_until(fn, timeout, interval=15, desc=""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    pytest.fail(f"timeout waiting: {desc}; last={last}")


@pytest.fixture(scope="module")
def admin_token():
    r = _http("POST", "/api/auth/login", body={
        "username": ADMIN_USER, "password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text[:200]
    return r.json()["token"]


@pytest.fixture(scope="module")
def webhook_secret(admin_token):
    def _via_api():
        r = _http("GET", "/api/repos/managed", token=admin_token)
        data = r.json()
        items = data if isinstance(data, list) else (data.get("repos") or data.get("data") or [])
        for it in items:
            if it.get("full_name") == REPO:
                return it.get("gitcode_webhook_token") or it.get("webhook_secret") or ""
        return ""
    return _wait_until(lambda: _via_api() or None, 60, desc="webhook secret")


def test_01_create_credentials_and_bind_platform(admin_token):
    r = _http("POST", "/api/settings/runtime-credentials", token=admin_token,
              body={"name": f"e2e-sb-global-{uuid.uuid4().hex[:6]}",
                    "cred_type": "sandbox", "platform": "cubesandbox",
                    "scope": "global"})
    assert r.status_code == 403, (r.status_code, r.text[:200])
    for scope, extra in (("repo", {"repo_key": REPO_KEY}),):
        r = _http("POST", "/api/settings/runtime-credentials", token=admin_token,
                  body={"name": f"e2e-sb-{scope}-{uuid.uuid4().hex[:6]}",
                        "cred_type": "sandbox", "platform": "cubesandbox",
                        "scope": scope, **extra})
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        assert data["token"].startswith("rta_")
        CRED[scope] = {"id": data["id"], "token": data["token"]}

    r = _http("GET", "/api/settings/sandbox-provider-configs", token=admin_token)
    cfgs = r.json()
    items = cfgs if isinstance(cfgs, list) else (cfgs.get("configs") or cfgs.get("data") or [])
    for scope in ("global", "repo"):
        cid = CRED[scope]["id"]
        prov = next((p for p in items
                     if p.get("runtime_credential_id") == cid), None)
        assert prov, f"provider row missing for cred {cid}"
        assert prov.get("provider_uid"), f"provider_uid empty for cred {cid} (regression)"
        assert (prov.get("endpoint") or "").strip() == "", \
            "provider endpoint should start empty until user binds platform"
        pu = _http("PUT", f"/api/settings/sandbox-providers/{prov['id']}",
                   token=admin_token, body={"endpoint": CUBE})
        assert pu.status_code < 400, pu.text[:200]
        CRED[scope]["provider_id"] = prov["id"]


def test_02_install_two_workers():
    for scope in ("GLOBAL", "REPO"):
        token = CRED[scope]["token"]
        out = _ssh(
            f"curl -sSL {CTRL}/api/runtime/install -o /tmp/iw-{scope.lower()}.sh && "
            f"nohup bash /tmp/iw-{scope.lower()}.sh --server {CTRL} --token {token} "
            f"> /tmp/iw-{scope.lower()}.log 2>&1 & echo started")
        assert "started" in out


def test_03_workers_registered_and_engines_detected():
    def _check():
        for scope in ("global", "repo"):
            token = CRED[scope]["token"]
            r = requests.get(f"{CTRL}/api/settings/sandbox-templates?page_size=0",
                             headers={"Authorization": f"Bearer {token}"}, timeout=15)
            tpls = (r.json() or {}).get("templates") or []
            with_engines = [t for t in tpls
                            if t.get("enabled") and (t.get("engines") or "")]
            if not with_engines:
                return None
        return True
    assert _wait_until(_check, PROBE_TIMEOUT, desc="per-credential template with detected engines")


def test_04_engines_online_with_uid(admin_token):
    def _check():
        for scope in ("global", "repo"):
            token = CRED[scope]["token"]
            r = requests.get(f"{CTRL}/api/settings/agent-runtimes?type=sandbox",
                             headers={"Authorization": f"Bearer {token}"}, timeout=15)
            rows = _unwrap(r)
            mine = [x for x in rows
                    if x.get("status") == "online" and x.get("engine_uid")]
            if not mine:
                return None
            CRED[scope]["engine_uid"] = mine[0].get("engine_uid")
        return True
    assert _wait_until(_check, 300, desc="sandbox engines online with engine_uid")


def test_05_scene_bind_trigger_vod_on_sandbox(admin_token, webhook_secret):
    engine_uid = CRED["repo"].get("engine_uid") or ""
    assert engine_uid, "no sandbox engine uid from S4"
    _bind_active_scene_nodes(admin_token, engine_uid)

    iid = int(time.time()) % 100000
    payload = {
        "action": "open", "action_desc": "opened", "event": "issue",
        "repository": {"full_name": REPO, "path_with_namespace": REPO,
                       "owner": {"username": REPO.split("/")[0]}},
        "issue": {"iid": iid, "number": 0,
                  "title": f"[e2e] add e2e-{uuid.uuid4().hex[:6]}.txt (dev task)",
                  "body": "Add the file in repo root with content: ok. Then hand off to the next stage.",
                  "state": "open", "user": {"username": REPO.split("/")[0]}},
    }
    r = requests.post(f"{CTRL}/webhook/gitcode",
                      headers={"Content-Type": "application/json",
                               "X-GitCode-Token": webhook_secret,
                               "X-Gitcode-Event": "Issue Hook"},
                      data=json.dumps(payload), timeout=20)
    assert r.status_code == 200, r.text[:200]

    def _completed():
        for t in _cred_tasks_all():
            if t.get("agent_type") == "vod":
                if t.get("status") == "completed":
                    return t
                if t.get("status") == "failed":
                    pytest.fail(f"vod task failed: {t.get('errors') or t.get('result_text')}")
        return None
    task = _wait_until(_completed, TASK_TIMEOUT, interval=20,
                       desc="vod task completed on sandbox engine")
    CRED["vod_task"] = task.get("id") or ""


def test_06_a2a_handoff_advanced(admin_token):
    vod_task = CRED.get("vod_task", "")

    def _advanced():
        for t in _cred_tasks_all():
            if t.get("id") == vod_task:
                continue
            if t.get("agent_type") != "vod" and t.get("status") in ("running", "completed"):
                return t
            if t.get("status") == "failed" and t.get("agent_type") != "vod":
                pytest.fail(f"next-node task failed: {t.get('errors') or t.get('result_text')}")
        return None
    nxt = _wait_until(_advanced, 600, interval=20, desc="a2a advanced next-node task")
    assert nxt.get("agent_type") in ("issue", "coding", "qa", "sre"), nxt



def _unwrap(r):
    data = r.json()
    return data.get("runtimes") or data.get("data") or (data if isinstance(data, list) else [])


def _bind_active_scene_nodes(admin_token, engine_uid):
    r = _http("GET", "/api/scenes/with-pipeline", token=admin_token)
    data = r.json()
    scenes = data if isinstance(data, list) else (data.get("scenes") or data.get("data") or [])
    target = None
    for s in scenes:
        if s.get("repo_key") == REPO_KEY and s.get("is_active"):
            target = s
    assert target, "no active scene for repo"
    nodes = target.get("nodes") or []
    for n in nodes:
        if n.get("enabled"):
            n["engine_runtime_ids"] = [engine_uid]
    sid = target.get("scene_id") or target.get("id")
    put = _http("PUT", f"/api/scenes/{sid}", token=admin_token, body={"nodes": nodes})
    if put.status_code >= 400:
        put = _http("PUT", f"/api/pipeline/scenes/{sid}",
                    token=admin_token, body={"nodes": nodes})
    assert put.status_code < 400, put.text[:200]


def _cred_tasks_all():
    out, seen = [], set()
    for scope in ("global", "repo"):
        cid = CRED.get(scope, {}).get("id")
        if not cid:
            continue
        r = _http("GET", f"/api/runtime/credentials/{cid}/tasks", token=CRED[scope]["token"])
        if r.status_code != 200:
            continue
        for t in (r.json() or {}).get("tasks") or []:
            if t.get("id") in seen:
                continue
            seen.add(t.get("id"))
            out.append(t)
    return out
