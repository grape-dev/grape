#!/usr/bin/env python3
"""Containerized end-to-end test for grape-context.

Starts isolated MySQL, mgmt and event containers plus a local mock Git
platform (GitHub-style API, smart HTTP git) and LLM endpoint, then exercises
triggering, evaluation, generation, publishing, retries, locking, governance,
evolution and source deletion through the real HTTP/DB/git surfaces.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parents[1]
WORK_DIR = E2E_DIR / ".work"
COMPOSE_FILE = E2E_DIR / "compose.e2e.yaml"
PROJECT = "grape-context-e2e"
MGMT = "http://127.0.0.1:39081"
EVENT = "http://127.0.0.1:39082"
MOCK = "https://127.0.0.1:39443"
TARGET = "e2e:owner/issues"
TARGET_PATH = "/api/grape-context/targets/" + TARGET
BINDING = {
    "short_name": "app", "provider": "e2e",
    "owner": "owner", "repo": "issues", "kind": "issue",
}
DB_NAME = "grape_db"
DB_PASSWORD = ""
ROOT_PASSWORD = ""
API_TOKEN = ""
ADMIN_TOKEN = ""
RUNTIME: dict[str, str] = {}
CONFIG: dict = {}
CHECKS: list[str] = []


def log(msg: str) -> None:
    print(f"[e2e] {msg}", flush=True)


def check(name: str) -> None:
    CHECKS.append(name)
    log(f"PASS {name}")


def run(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None,
        check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env,
                          capture_output=capture, text=True)
    if check and proc.returncode != 0:
        out = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{out[-3000:]}")
    return proc


def compose(*args: str, check: bool = True, capture: bool = False):
    cmd = [
        "docker", "compose", "--env-file", str(WORK_DIR / "env"),
        "-p", PROJECT, "-f", str(COMPOSE_FILE), *args,
    ]
    return run(cmd, cwd=E2E_DIR, check=check, capture=capture)


def sql_lit(value) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def db_exec(sql: str) -> None:
    compose("exec", "-T", "mysql", "mysql", "-uroot", f"-p{ROOT_PASSWORD}",
            "--default-character-set=utf8mb4", DB_NAME, "-e", sql, capture=True)


def db_tsv(sql: str) -> list[list[str]]:
    proc = compose("exec", "-T", "mysql", "mysql", "-uroot", f"-p{ROOT_PASSWORD}",
                   "--default-character-set=utf8mb4", "-N", "-B", "-r",
                   DB_NAME, "-e", sql, capture=True)
    return [line.split("\t") for line in proc.stdout.splitlines() if line != ""]


def unit_row(unit_key: str) -> dict | None:
    rows = db_tsv(
        "SELECT state, attempts, force_flag, "
        "COALESCE(REPLACE(last_error, CHAR(10), ' '), ''), next_retry_at, "
        "updated_at, source_hash FROM grape_t_grape_context_unit "
        f"WHERE unit_key={sql_lit(unit_key)}")
    if not rows:
        return None
    row = rows[0]
    return {
        "state": row[0],
        "attempts": int(float(row[1] or 0)),
        "force": row[2] == "1",
        "last_error": row[3],
        "next_retry_at": float(row[4] or 0),
        "updated_at": float(row[5] or 0),
        "source_hash": row[6],
    }


def target_row() -> dict:
    rows = db_tsv(
        "SELECT enabled, publish_state, publish_attempts, publish_next_retry_at, "
        "COALESCE(REPLACE(last_error, CHAR(10), ' '), ''), aggregate_state_json "
        "FROM grape_t_grape_context_target "
        f"WHERE target_key={sql_lit(TARGET)}")
    if not rows:
        raise RuntimeError("target row missing")
    row = rows[0]
    return {
        "enabled": row[0] == "1",
        "publish_state": row[1],
        "publish_attempts": int(float(row[2] or 0)),
        "publish_next_retry_at": float(row[3] or 0),
        "last_error": row[4],
        "aggregate_state": json.loads(row[5] or "{}"),
    }


def write_certs() -> None:
    certs = WORK_DIR / "certs"
    certs.mkdir(parents=True, exist_ok=True)
    ca_cnf = certs / "ca.cnf"
    srv_cnf = certs / "server.cnf"
    ca_cnf.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3_ca\nprompt=no\n"
        "[dn]\nCN=E2E Mock CA\n"
        "[v3_ca]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
        encoding="utf-8")
    srv_cnf.write_text(
        "[req]\ndistinguished_name=dn\nreq_extensions=v3_req\nprompt=no\n"
        "[dn]\nCN=mock\n"
        "[v3_req]\nsubjectAltName=DNS:mock,DNS:localhost,IP:127.0.0.1\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n",
        encoding="utf-8")
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(certs / "ca.key"), "-out", str(certs / "ca.pem"),
         "-days", "30", "-config", str(ca_cnf)], check=True)
    run(["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(certs / "server.key"), "-out", str(certs / "server.csr"),
         "-config", str(srv_cnf)], check=True)
    run(["openssl", "x509", "-req", "-in", str(certs / "server.csr"),
         "-CA", str(certs / "ca.pem"), "-CAkey", str(certs / "ca.key"),
         "-CAcreateserial", "-out", str(certs / "server.crt"),
         "-days", "30", "-extensions", "v3_req", "-extfile", str(srv_cnf)],
        check=True)
    for path in certs.iterdir():
        os.chmod(path, 0o644)


def write_config_file() -> None:
    path = WORK_DIR / "grape-context.json"
    path.write_text(json.dumps(CONFIG, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    os.chmod(path, 0o644)


def init_config() -> None:
    template = json.loads(
        (E2E_DIR / "configs" / "grape-context.json").read_text(encoding="utf-8"))
    CONFIG.clear()
    CONFIG.update({
        "min_regeneration_interval": 0,
        "aggregate_interval_seconds": 86400,
        "governance_interval_seconds": 3600,
        "evolution_interval_seconds": 2,
        "retry_backoff_base": 5,
        "retry_backoff_cap": 10,
        "publish_backoff_base": 5,
        "publish_backoff_cap": 10,
        "lock_ttl": 30,
        "claim_lease_seconds": 60,
        "scan_time_limit_seconds": 300,
        "asset_timeout_seconds": 5,
        "asset_max_images": 8,
        "extractor_backend": "llm",
        "llm": {
            "base_url": "http://mock:8000/v1",
            "model": "e2e-model",
            "api_key_env": "GRAPE_CONTEXT_LLM_API_KEY",
            "timeout": 30,
            "max_images": 4,
        },
        "worker": {
            "agent_session_id": "e2e-worker-session",
            "runtime_id": 1,
            "pool_agent_type": "",
            "agent_type": "issue",
            "repo_key": TARGET,
            "issue_id": "",
            "cwd": "",
            "timeout_seconds": 30,
            "poll_interval": 0.2,
        },
    })
    if isinstance(template.get("llm"), dict):
        CONFIG["llm"].update(template["llm"])
        CONFIG["llm"]["base_url"] = "http://mock:8000/v1"
        CONFIG["llm"]["model"] = "e2e-model"
        CONFIG["llm"]["api_key_env"] = "GRAPE_CONTEXT_LLM_API_KEY"
    CONFIG["extractor_backend"] = "llm"
    write_config_file()


def update_config(**overrides) -> None:
    CONFIG.update(overrides)
    write_config_file()


def write_env() -> None:
    global DB_PASSWORD, ROOT_PASSWORD
    DB_PASSWORD = "db_" + secrets.token_urlsafe(18)
    ROOT_PASSWORD = "root_" + secrets.token_urlsafe(18)
    RUNTIME["jwt"] = secrets.token_urlsafe(48)
    RUNTIME["enc"] = secrets.token_urlsafe(32)
    RUNTIME["admin_password"] = "Adm_" + secrets.token_urlsafe(18)
    RUNTIME["webhook_secret"] = "whsec_" + secrets.token_urlsafe(24)
    RUNTIME["llm_key"] = "llm_" + secrets.token_urlsafe(24)
    lines = [
        f"JWT_SECRET={RUNTIME['jwt']}",
        f"GRAPE_DB_ENCRYPTION_KEY={RUNTIME['enc']}",
        f"GRAPE_ADMIN_PASSWORD={RUNTIME['admin_password']}",
        f"MYSQL_ROOT_PASSWORD={ROOT_PASSWORD}",
        f"MYSQL_DATABASE={DB_NAME}",
        "MYSQL_USER=grape",
        f"MYSQL_PASSWORD={DB_PASSWORD}",
        "DEVOPS_DB_BACKEND=mysql",
        "DEVOPS_DB_HOST=mysql",
        "DEVOPS_DB_PORT=3306",
        "DEVOPS_DB_USER=grape",
        f"DEVOPS_DB_PASSWORD={DB_PASSWORD}",
        f"DEVOPS_DB_NAME={DB_NAME}",
        "GRAPE_DDL_OWNER_GUARD=0",
        # Single-database deployment matches compose.dev.yaml's shared MySQL layout.
        "GRAPE_SCHEMA_MODE=0",
        "GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS=1",
        "GRAPE_CONTEXT_LLM_BASE_URL=http://mock:8000/v1",
        "GRAPE_CONTEXT_LLM_MODEL=e2e-model",
        f"GRAPE_CONTEXT_LLM_API_KEY={RUNTIME['llm_key']}",
        "METRICS_ADDR=127.0.0.1:9090",
        "OBS_ENABLED=false",
        "TZ=Asia/Shanghai",
        "RUNTIME_MAX_CONCURRENT_TASKS=2",
    ]
    (WORK_DIR / "env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(WORK_DIR / "env", 0o600)
    server_config = {
        "server_base_url": "http://mgmt:38081",
        "webhook_url": "http://event:38082/webhook/gitcode",
    }
    (WORK_DIR / "server-config.json").write_text(
        json.dumps(server_config, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(WORK_DIR / "server-config.json", 0o644)


def build_images() -> None:
    env = os.environ.copy()
    env["TAG"] = "grape-e2e"
    env["GRAPE_REVISION"] = "e2e"
    log("building mgmt/event images")
    run(["docker", "buildx", "bake", "mgmt", "event"], cwd=REPO_ROOT, env=env)


def seed_api_key() -> str:
    token = "grape_" + secrets.token_urlsafe(40)
    digest = hashlib.sha256(token.encode()).hexdigest()
    secret = RUNTIME["webhook_secret"]
    sql = (
        "INSERT IGNORE INTO grape_accounts "
        "(id, username, email, email_source, password_hash, nickname, status, token_version, email_verified) "
        "VALUES ('e2e-user-0001', 'e2e', 'e2e@example.com', 'user', '', 'e2e', 1, 0, 1); "
        "INSERT INTO api_tokens (user_id, token_sha256, name, scopes, revoked, created_at) "
        f"VALUES ('e2e-user-0001', '{digest}', 'e2e', '[\"public\"]', 0, '2026-12-20T00:00:00Z'); "
        "INSERT IGNORE INTO managed_repos "
        "(repo_key, repo_owner, repo_name, full_name, webhook_secret, created_at) "
        f"VALUES ('e2e:owner/issues', 'owner', 'issues', 'owner/issues', {sql_lit(secret)}, "
        "'2026-12-20T00:00:00Z');"
    )
    db_exec(sql)
    return token


def request(base: str, method: str, path: str, *, body=None, raw_body: bytes | None = None,
            token: str | None = None,
            headers: dict | None = None, ssl_ctx: ssl.SSLContext | None = None,
            timeout: float = 60.0) -> tuple[int, dict | list | str]:
    if raw_body is not None:
        data = raw_body
    else:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(base + path, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        return status, json.loads(raw) if raw else {}
    except Exception:
        return status, raw


def admin(method: str, path: str, body=None) -> tuple[int, dict | list | str]:
    return request(MGMT, method, path, body=body, token=ADMIN_TOKEN)


def admin_login() -> str:
    status, body = request(MGMT, "POST", "/api/admin/login",
                           body={"username": "admin", "password": RUNTIME["admin_password"]})
    assert status == 200 and isinstance(body, dict) and body.get("token"), (status, body)
    assert body.get("pwd_initial") is False, body
    return str(body["token"])


def wait_tcp(host: str, port: int, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"port not ready: {host}:{port}")


def wait_for(predicate, *, timeout: float = 45.0, interval: float = 0.3,
             what: str = "condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            result = predicate()
            if result:
                return result
            last = result
        except Exception as exc:
            last = exc
        time.sleep(interval)
    raise RuntimeError(f"timeout waiting for {what}: {last}")


def wait_admin(token: str, timeout: float = 90.0) -> None:
    def ready():
        status, payload = request(MGMT, "GET", "/api/grape-context/targets", token=token)
        return status == 200 and isinstance(payload, dict)
    wait_for(ready, timeout=timeout, interval=1.0, what="mgmt admin API")


def debug_state(ctx: ssl.SSLContext) -> dict:
    status, payload = request(MOCK, "GET", "/debug/state", ssl_ctx=ctx)
    if status != 200 or not isinstance(payload, dict):
        raise RuntimeError(f"mock debug endpoint failed: {status} {payload}")
    return payload


def mock_post(ctx: ssl.SSLContext, path: str, body: dict) -> dict:
    status, payload = request(MOCK, "POST", path, body=body, ssl_ctx=ctx)
    if status != 200 or not isinstance(payload, dict):
        raise RuntimeError(f"mock control failed: {path} {status} {payload}")
    return payload


def set_failures(ctx: ssl.SSLContext, **counts) -> None:
    mock_post(ctx, "/debug/fail", counts)


def update_issue(ctx: ssl.SSLContext, number: int, **fields) -> dict:
    return mock_post(ctx, f"/debug/issue/{number}", fields)


def tamper_file(ctx: ssl.SSLContext, path: str, content: str) -> dict:
    return mock_post(ctx, "/debug/tamper", {"path": path, "content": content})


def manifest_of(state: dict) -> dict | None:
    raw = state["files"].get("grape-context/manifest.json")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def logical_files(state: dict) -> dict[str, str]:
    prefix = "grape-context/"
    return {k[len(prefix):]: v for k, v in state["files"].items()
            if k.startswith(prefix) and k != "grape-context/manifest.json"}


def file_hash(content: str) -> str:
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_manifest_files(state: dict) -> bool:
    manifest = manifest_of(state)
    if not manifest:
        return False
    files = logical_files(state)
    for entry in manifest.get("entries", {}).values():
        for path, digest in entry.get("files", {}).items():
            if files.get(path) is None or file_hash(files[path]) != digest:
                return False
    for agg in manifest.get("aggregates", {}).values():
        for path, digest in agg.get("files", {}).items():
            if files.get(path) is None or file_hash(files[path]) != digest:
                return False
    return True


def wait_state(ctx: ssl.SSLContext, predicate, *, what: str, timeout: float = 60.0,
               stable: bool = True) -> dict:
    def check():
        state = debug_state(ctx)
        if stable and (not state.get("main_sha")
                       or state.get("main_sha") != state.get("rolling_sha")):
            return None
        return state if predicate(state) else None
    return wait_for(check, timeout=timeout, interval=0.4, what=what)


def wait_quiet(ctx: ssl.SSLContext, *, timeout: float = 45.0, hold: float = 2.8) -> None:
    deadline = time.time() + timeout
    quiet_since = None
    while time.time() < deadline:
        state = debug_state(ctx)
        rows = db_tsv("SELECT COUNT(*) FROM grape_t_grape_context_unit")
        count = int(rows[0][0]) if rows and rows[0] else 0
        ok = (state.get("main_sha") and state["main_sha"] == state["rolling_sha"]
              and not state.get("in_flight") and count == 0
              and all(pr.get("merged") for pr in state.get("prs", [])))
        if ok:
            if quiet_since is None:
                quiet_since = time.time()
            elif time.time() - quiet_since >= hold:
                return
        else:
            quiet_since = None
        time.sleep(0.3)
    raise RuntimeError("timeout waiting for scheduler quiet state")


def extract_calls(state: dict, marker: str | None = None) -> list[dict]:
    calls = [c for c in state.get("llm_calls", []) if c.get("kind") == "extract"]
    if marker is not None:
        calls = [c for c in calls if marker in str(c.get("title") or "")]
    return calls


def aggregate_calls(state: dict) -> list[dict]:
    return [c for c in state.get("llm_calls", []) if c.get("kind") == "aggregate"]


def _sign_webhook(raw: bytes) -> str:
    digest = hmac.new(RUNTIME["webhook_secret"].encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def webhook(payload: dict | list, provider: str = "e2e", *,
            include_signature: bool = True, signature: str | None = None) -> tuple[int, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    delivery_id = secrets.token_hex(16)
    headers = {"X-E2E-Event": "issues", "X-GitHub-Delivery": delivery_id}
    if include_signature:
        headers["X-Hub-Signature-256"] = signature if signature is not None else _sign_webhook(raw)
    status, body = request(EVENT, "POST", f"/webhook/{provider}",
                           raw_body=raw, headers=headers)
    if status == 200 and provider == "e2e":
        def drained() -> bool:
            rows = db_tsv(
                "SELECT state FROM grape_t_grape_context_webhook "
                f"WHERE repo_key='e2e:owner/issues' AND delivery_id={sql_lit(delivery_id)}")
            return not rows or rows[0][0] == "consumed"
        wait_for(drained, timeout=20, interval=0.2,
                 what="grape-context webhook inbox drain")
    return status, body if isinstance(body, dict) else {"raw": body}


def issue_event(number: int, action: str = "opened") -> dict:
    return {
        "action": action,
        "repository": {"full_name": "owner/issues"},
        "issue": {"number": number},
    }


def refresh(unit_key: str, *, force: bool = False,
            wait: bool = False) -> tuple[int, dict]:
    status, body = admin("POST", "/api/grape-context/units/refresh", {
        "target_key": TARGET, "kind": "issue", "unit_key": unit_key,
        "force": force,
    })
    return status, body if isinstance(body, dict) else {"raw": body}


def put_target(sources: list[dict], enabled: bool = True) -> tuple[int, dict]:
    status, body = admin("PUT", TARGET_PATH, {"enabled": enabled, "sources": sources})
    return status, body if isinstance(body, dict) else {"raw": body}


def due_scan() -> dict:
    status, body = admin("POST", "/api/grape-context/due-scan")
    assert status == 202 and isinstance(body, dict), body
    return body


def insert_lock(lock_key: str, holder: str, ttl: int = 120) -> None:
    now = int(time.time())
    db_exec(
        "REPLACE INTO distributed_locks "
        "(lock_key, holder, locked_at, expires_at, update_at, created_at) VALUES ("
        f"{sql_lit(lock_key)}, {sql_lit(holder)}, {now}, {now + ttl}, {now}, {now})")


def delete_lock(lock_key: str) -> None:
    db_exec(f"DELETE FROM distributed_locks WHERE lock_key={sql_lit(lock_key)}")


def lock_row(lock_key: str) -> dict | None:
    rows = db_tsv(
        "SELECT holder, locked_at, expires_at, update_at FROM distributed_locks "
        f"WHERE lock_key={sql_lit(lock_key)}")
    if not rows:
        return None
    row = rows[0]
    return {"holder": row[0], "locked_at": int(float(row[1] or 0)),
            "expires_at": int(float(row[2] or 0)), "update_at": int(float(row[3] or 0))}


def mock_delay(ctx: ssl.SSLContext, **delays) -> None:
    mock_post(ctx, "/debug/delay", delays)


def show_diagnostics() -> None:
    for service in ("mgmt", "scheduler2", "event", "mock"):
        proc = compose("logs", "--tail=200", service, capture=True, check=False)
        print(f"\n===== {service} logs =====\n{(proc.stdout or '')[-16000:]}", flush=True)


def cleanup_success() -> None:
    compose("down", "-v", check=False)
    for tag in ("grape-e2e-mgmt:e2e", "grape-e2e-mgmt:latest",
                "grape-e2e-event:e2e", "grape-e2e-event:latest"):
        run(["docker", "image", "rm", "-f", tag], check=False, capture=True)
    shutil.rmtree(WORK_DIR, ignore_errors=True)


def step_auth_and_validation(ctx: ssl.SSLContext) -> None:
    log("step: auth, validation and target configuration")
    unauth = [
        ("GET", "/api/grape-context/targets", None),
        ("PUT", TARGET_PATH, {"enabled": True, "sources": [BINDING]}),
        ("POST", "/api/grape-context/units/refresh",
         {"target_key": TARGET, "kind": "issue", "unit_key": "app-issue-1"}),
        ("POST", "/api/grape-context/due-scan", None),
        ("POST", "/api/grape-context/consolidate",
         {"target_key": TARGET, "kind": "issue"}),
        ("POST", "/api/grape-context/governance/inspect", {"target_key": TARGET}),
        ("POST", "/api/grape-context/evolution/decide", {"target_key": TARGET}),
    ]
    for method, path, body in unauth:
        status, payload = request(MGMT, method, path, body=body)
        assert status == 401, f"expected 401 for {method} {path}: {status} {payload}"
    bad_sources = [
        [BINDING, dict(BINDING)],
        [dict(BINDING, short_name="bad/name")],
        [dict(BINDING, owner="..")],
        [dict(BINDING, repo="../escape")],
        [dict(BINDING, kind="unknown")],
    ]
    for sources in bad_sources:
        status, body = put_target(sources)
        assert status == 400, f"expected 400 for invalid sources {sources}: {status} {body}"
    status, body = put_target([BINDING])
    assert status == 200, f"target PUT failed: {status} {body}"
    assert body.get("target_key") == TARGET and body.get("enabled") is True
    status, body = admin("GET", TARGET_PATH)
    assert status == 200 and body["sources"][0]["short_name"] == "app"
    status, body = request(MGMT, "GET", TARGET_PATH, token=API_TOKEN)
    assert status == 403, (status, body)
    status, body = request(MGMT, "GET", "/api/grape-context/targets", token=API_TOKEN)
    assert status == 200 and body == {"targets": []}, (status, body)
    status, body = request(MGMT, "PUT", TARGET_PATH, token=API_TOKEN,
                           body={"enabled": True, "sources": [BINDING]})
    assert status == 403, (status, body)
    status, body = request(MGMT, "POST", "/api/grape-context/due-scan", token=API_TOKEN)
    assert status == 403, (status, body)
    status, body = request(MGMT, "POST", "/api/grape-context/consolidate",
                           token=API_TOKEN, body={})
    assert status == 403, (status, body)
    status, body = admin("PUT", "/api/grape-context/targets/e2e:owner/bad%20repo",
                         {"enabled": True, "sources": [BINDING]})
    assert status == 400, (status, body)
    status, body = webhook({"action": "opened", "issue": {"number": 1}})
    assert status == 400, (status, body)
    status, body = webhook(["not-an-object"])
    assert status == 400, (status, body)
    status, body = webhook(issue_event(1), include_signature=False)
    assert status == 401, (status, body)
    status, body = webhook(issue_event(1), signature="sha256=" + "0" * 64)
    assert status == 403, (status, body)
    status, body = refresh("not-a-valid-unit-key")
    assert status == 400, (status, body)
    status, body = admin("GET", "/api/grape-context/targets/e2e:missing/none")
    assert status == 404, (status, body)
    status, body = webhook({"action": "opened",
                            "repository": {"full_name": "attackerowner/issues"},
                            "issue": {"number": 1}})
    assert status == 404, (status, body)
    status, body = webhook(issue_event(1, action="deleted"))
    assert status == 200, (status, body)
    time.sleep(0.3)
    assert unit_row("app-issue-1") is None
    status, body = webhook(issue_event(1), provider="other")
    assert status == 404, (status, body)
    # Settle the aggregate schedule for an empty target before the first unit.
    scan = due_scan()
    assert isinstance(scan, dict), scan
    check("auth-and-validation")


def step_issue1_publish(ctx: ssl.SSLContext) -> dict:
    log("step: issue 1 webhook -> evaluate -> generate -> publish")
    status, body = webhook(issue_event(1))
    assert status == 200, body

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        if not manifest or "app-issue-1" not in manifest.get("entries", {}):
            return False
        return "grape-context/issue/app-issue-1/issue.md" in state["files"]

    state = wait_state(ctx, published, what="issue 1 publish")
    manifest = manifest_of(state)
    issue_md = state["files"]["grape-context/issue/app-issue-1/issue.md"]
    for needle in (
            "缓存键缺少租户导致跨租户读取旧数据",
            "线上日志确认 key 为 user:1，未带 tenant",
            "reply_to: comment-1",
            "↳ quote comment-1 lines 1",
            "已修复租户维度。",
            "获取失败（resolved address is not allowed）",
            "获取失败（host is not allowed）",
            "获取失败（only https URLs are allowed）",
            "app:owner/issues#1"):
        assert needle in issue_md, f"missing {needle!r} in issue.md"
    calls = extract_calls(state, "跨租户")
    assert len(calls) == 1 and calls[0]["image_count"] == 0, calls
    assert manifest["schema_version"] == 1
    assert manifest["kind_versions"]["issue"] == 1
    assert manifest["sources_fingerprint"]
    entry = manifest["entries"]["app-issue-1"]
    assert set(entry["files"]) == {
        "issue/app-issue-1/issue.md",
        "issue/app-issue-1/abstract.md",
        "issue/app-issue-1/overview.md",
    }, entry["files"]
    assert manifest["aggregates"]["issue"]["groups"]
    assert "grape-context/issue/similar.md" in state["files"]
    assert "grape-context/issue/index.md" in state["files"]
    assert verify_manifest_files(state), "manifest file hash mismatch"
    assert state["prs"] and all(pr.get("merged") for pr in state["prs"]), state["prs"]
    assert state["main_sha"] == state["rolling_sha"]
    check("issue1-publish-and-asset-security")
    return state


def step_duplicate_skip(ctx: ssl.SSLContext, before: dict) -> None:
    log("step: duplicate webhook skipped by content hash")
    before_extract = len(extract_calls(before, "跨租户"))
    before_prs = len(before["prs"])
    before_manifest = manifest_of(before)
    status, body = webhook(issue_event(1))
    assert status == 200, body
    wait_for(lambda: unit_row("app-issue-1") is None,
             timeout=15, what="duplicate work removal")
    time.sleep(1.2)
    after = debug_state(ctx)
    assert len(extract_calls(after, "跨租户")) == before_extract, after["llm_calls"]
    assert len(after["prs"]) == before_prs, after["prs"]
    assert after["main_sha"] == before["main_sha"]
    assert manifest_of(after)["entries"]["app-issue-1"] == before_manifest["entries"]["app-issue-1"]
    check("duplicate-skip")


def step_issue2_and_consolidate(ctx: ssl.SSLContext) -> None:
    log("step: issue 2 via admin refresh and aggregate consolidation")
    status, body = refresh("app-issue-2", wait=True)
    assert status == 200 and body.get("accepted") is True, body

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        return bool(manifest and "app-issue-2" in manifest.get("entries", {}))

    state = wait_state(ctx, published, what="issue 2 publish")
    issue2_md = state["files"]["grape-context/issue/app-issue-2/issue.md"]
    assert "热点接口缓存过期时数据库被并发查询打满" in issue2_md
    similar = state["files"]["grape-context/issue/similar.md"]
    assert similar.count("- app-issue-") == 2, similar
    assert "cache-module的缓存击穿功能" in similar, similar
    assert len(extract_calls(state, "热点接口")) == 1, state["llm_calls"]
    assert verify_manifest_files(state)

    before_agg = len(aggregate_calls(state))
    status, body = admin("POST", "/api/grape-context/consolidate",
                         {"target_key": TARGET, "kind": "issue"})
    assert status == 202 and body.get("accepted") is True, (status, body)

    def consolidated(state: dict) -> bool:
        manifest = manifest_of(state)
        if not manifest:
            return False
        text = state["files"].get("grape-context/issue/similar.md", "")
        return (len(aggregate_calls(state)) > before_agg
                and "## cache-module的缓存功能" in text
                and "cache-module的缓存击穿功能" not in text
                and text.count("## ") == 1
                and text.count("- app-issue-") == 2
                and len(manifest["aggregates"]["issue"]["groups"]) == 1
                and len(manifest["entries"]) == 2)

    state = wait_state(ctx, consolidated, what="aggregate consolidation")
    assert verify_manifest_files(state)
    check("issue2-refresh-and-consolidation")


def step_force_refresh(ctx: ssl.SSLContext) -> None:
    log("step: force refresh bypasses unchanged hash")
    before = debug_state(ctx)
    before_extract = len(extract_calls(before, "跨租户"))
    before_prs = len(before["prs"])
    status, body = refresh("app-issue-1", force=True, wait=True)
    assert status == 200 and body.get("accepted") is True, body

    def published(state: dict) -> bool:
        return (len(extract_calls(state, "跨租户")) > before_extract
                and len(state["prs"]) > before_prs
                and verify_manifest_files(state))

    state = wait_state(ctx, published, what="force refresh publish")
    assert len(extract_calls(state, "跨租户")) == before_extract + 1
    check("force-refresh")


def step_source_change(ctx: ssl.SSLContext) -> None:
    log("step: source content change triggers regeneration")
    before = debug_state(ctx)
    before_hash = manifest_of(before)["entries"]["app-issue-1"]["source_hash"]
    before_extract = len(extract_calls(before, "跨租户"))
    update_issue(
        ctx, 1,
        title="缓存键缺少租户导致跨租户读取旧数据（更新）",
        body=("更新内容：缓存键缺少租户导致跨租户读取旧数据。\n\n"
              "追加：缓存键需要包含 tenant_id。\n\n"
              "![缓存架构图](https://mock/assets/pic.png)"),
        updated_at="2026-12-20T10:00:00Z")
    status, body = webhook(issue_event(1))
    assert status == 200, body

    def changed(state: dict) -> bool:
        manifest = manifest_of(state)
        if not manifest:
            return False
        entry = manifest["entries"].get("app-issue-1")
        text = state["files"].get("grape-context/issue/app-issue-1/issue.md", "")
        return (entry is not None and entry["source_hash"] != before_hash
                and "追加：缓存键需要包含 tenant_id。" in text
                and len(extract_calls(state, "跨租户")) > before_extract
                and verify_manifest_files(state))

    state = wait_state(ctx, changed, what="source change publish")
    assert "更新" in state["files"]["grape-context/issue/app-issue-1/issue.md"]
    assert len(extract_calls(state, "跨租户")) == before_extract + 1
    check("source-change")


def step_transient_source_and_disabled(ctx: ssl.SSLContext) -> None:
    log("step: transient source failure, disabled target pause, resume retry")
    set_failures(ctx, get_issue=1)
    status, body = webhook(issue_event(3))
    assert status == 200, body

    row = wait_for(
        lambda: (lambda r: r if (r and r["state"] == "failed"
                                 and r["attempts"] >= 1) else None)(unit_row("app-issue-3")),
        timeout=20, what="issue 3 source failure row")
    assert row["next_retry_at"] > time.time() - 5, row
    assert "503" in row["last_error"] or "get_issue" in row["last_error"], row
    state = debug_state(ctx)
    assert "grape-context/issue/app-issue-3/issue.md" not in state["files"]
    assert not extract_calls(state, "缓存预热"), state["llm_calls"]
    assert state["injected"].get("get_issue", 0) >= 1, state["injected"]

    status, target = admin("GET", TARGET_PATH)
    assert status == 200
    sources = target["sources"]
    status, body = put_target(sources, enabled=False)
    assert status == 200 and body.get("enabled") is False, body
    status, body = refresh("app-issue-3")
    assert status == 200 and body.get("accepted") is False, body
    assert body.get("reason") == "target_unavailable", body
    status, body = webhook(issue_event(3))
    assert status == 200, body
    time.sleep(6.5)
    paused = unit_row("app-issue-3")
    assert paused and paused["state"] == "failed" and paused["attempts"] == 1, paused
    state = debug_state(ctx)
    assert not extract_calls(state, "缓存预热")

    status, body = put_target(sources, enabled=True)
    assert status == 200 and body.get("enabled") is True, body
    due_scan()

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        text = state["files"].get("grape-context/issue/app-issue-3/issue.md", "")
        return bool(manifest and "app-issue-3" in manifest.get("entries", {})
                    and "缓存预热任务并发重复执行" in text
                    and verify_manifest_files(state))

    state = wait_state(ctx, published, what="issue 3 retry publish")
    assert len(extract_calls(state, "缓存预热")) == 1, state["llm_calls"]
    check("transient-source-and-disabled-target")


def step_llm_transient(ctx: ssl.SSLContext) -> None:
    log("step: transient extractor failure with backoff retry")
    set_failures(ctx, llm_extract=1)
    status, body = webhook(issue_event(4))
    assert status == 200, body

    row = wait_for(
        lambda: (lambda r: r if (r and r["state"] == "failed"
                                 and r["attempts"] >= 1) else None)(unit_row("app-issue-4")),
        timeout=20, what="issue 4 LLM failure row")
    assert "LLM HTTP 503" in row["last_error"], row
    state = debug_state(ctx)
    assert "grape-context/issue/app-issue-4/issue.md" not in state["files"]
    assert state["injected"].get("llm_extract", 0) >= 1, state["injected"]
    assert not extract_calls(state, "瞬时失败")

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        text = state["files"].get("grape-context/issue/app-issue-4/issue.md", "")
        return bool(manifest and "app-issue-4" in manifest.get("entries", {})
                    and "LLM 瞬时失败重试场景" in text
                    and verify_manifest_files(state))

    state = wait_state(ctx, published, what="issue 4 retry publish", timeout=30)
    assert len(extract_calls(state, "瞬时失败")) == 1, state["llm_calls"]
    check("llm-transient-retry")


def step_publish_conflict(ctx: ssl.SSLContext) -> None:
    log("step: merge failure keeps ready work and reuses the open PR")
    before = debug_state(ctx)
    base_prs = len(before["prs"])
    base_main = before["main_sha"]
    set_failures(ctx, merge_pr=1)
    status, body = webhook(issue_event(5))
    assert status == 200, body

    def failed_publish():
        row = unit_row("app-issue-5")
        target = target_row()
        state = debug_state(ctx)
        if (row and row["state"] == "ready" and target["publish_state"] == "failed"
                and target["publish_attempts"] >= 1 and len(state["prs"]) == base_prs + 1):
            return state, target, row
        return None

    state, target, row = wait_for(failed_publish, timeout=25,
                                  what="merge failure state")
    assert "merge_pr" in target["last_error"].lower() or "503" in target["last_error"], target
    assert state["main_sha"] == base_main, (state["main_sha"], base_main)
    assert state["rolling_sha"] and state["rolling_sha"] != state["main_sha"]
    open_pr = state["prs"][-1]
    assert open_pr["state"] == "open" and open_pr["merged"] is False, open_pr
    open_number = open_pr["number"]
    assert len(extract_calls(state, "发布合并失败")) == 1, state["llm_calls"]
    assert state["injected"].get("merge_pr", 0) >= 1, state["injected"]

    def recovered(state: dict) -> bool:
        manifest = manifest_of(state)
        if not manifest or "app-issue-5" not in manifest.get("entries", {}):
            return False
        return (len(state["prs"]) == base_prs + 1
                and state["prs"][-1]["number"] == open_number
                and state["prs"][-1].get("merged") is True
                and verify_manifest_files(state))

    state = wait_state(ctx, recovered, what="issue 5 publish retry", timeout=30)
    target = target_row()
    assert target["publish_state"] == "ok" and target["publish_attempts"] == 0, target
    assert "发布合并失败重试场景" in state["files"]["grape-context/issue/app-issue-5/issue.md"]
    assert len(extract_calls(state, "发布合并失败")) == 1, state["llm_calls"]
    check("publish-conflict-open-pr-reuse")


def step_lock_busy(ctx: ssl.SSLContext) -> None:
    log("step: target lock contention holds ready work")
    before = debug_state(ctx)
    base_prs = len(before["prs"])
    base_main = before["main_sha"]
    lock_key = f"grape-context:{TARGET}"
    insert_lock(lock_key, "e2e-other", ttl=120)
    try:
        status, body = webhook(issue_event(6))
        assert status == 200, body
        wait_for(lambda: (lambda r: r if r and r["state"] == "ready" else None)(
            unit_row("app-issue-6")), timeout=20, what="issue 6 ready work")
        time.sleep(2.5)
        state = debug_state(ctx)
        assert "grape-context/issue/app-issue-6/issue.md" not in state["files"]
        assert state["main_sha"] == base_main, (state["main_sha"], base_main)
        assert len(state["prs"]) == base_prs, state["prs"]
        target = target_row()
        assert target["publish_state"] == "ok" and target["publish_attempts"] == 0, target
        assert unit_row("app-issue-6")["state"] == "ready"
    finally:
        delete_lock(lock_key)

    due_scan()

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        text = state["files"].get("grape-context/issue/app-issue-6/issue.md", "")
        return bool(manifest and "app-issue-6" in manifest.get("entries", {})
                    and "锁竞争暂停发布场景" in text
                    and len(state["prs"]) == base_prs + 1
                    and verify_manifest_files(state))

    state = wait_state(ctx, published, what="issue 6 publish after lock release")
    assert len(extract_calls(state, "锁竞争")) == 1, state["llm_calls"]
    check("lock-contention")


def step_lock_renewal(ctx: ssl.SSLContext) -> None:
    log("step: publish holds lock renewal across a slow merge")
    lock_key = f"grape-context:{TARGET}"
    before = debug_state(ctx)
    base_prs = len(before["prs"])
    update_config(lock_ttl=3)
    try:
        mock_delay(ctx, merge=4.0)
        status, body = refresh("app-issue-6", force=True, wait=False)
        assert status == 200 and body.get("accepted") is True, body
        observed: list[dict] = []
        deadline = time.time() + 20
        appeared = False
        while time.time() < deadline:
            row = lock_row(lock_key)
            if row:
                appeared = True
                observed.append(row)
                if len({item["expires_at"] for item in observed}) >= 2:
                    break
            elif appeared:
                break
            time.sleep(0.25)
        assert appeared, "publish lock was never acquired"
        assert observed[0]["holder"].startswith("grape-context-"), observed[0]
        assert len({item["expires_at"] for item in observed}) >= 2, observed
        wait_for(lambda: lock_row(lock_key) is None, timeout=15,
                 what="lock release after slow merge")
        wait_state(
            ctx,
            lambda state: len(state["prs"]) == base_prs + 1
            and verify_manifest_files(state),
            what="slow merge publish")
    finally:
        update_config(lock_ttl=30)
    check("lock-renewal")


def step_consolidation_failure(ctx: ssl.SSLContext) -> None:
    log("step: consolidation failure defers and retries")
    before = debug_state(ctx)
    before_agg = len(aggregate_calls(before))
    before_prs = len(before["prs"])
    before_similar = before["files"]["grape-context/issue/similar.md"]
    set_failures(ctx, llm_aggregate=1)
    status, body = admin("POST", "/api/grape-context/consolidate",
                         {"target_key": TARGET, "kind": "issue"})
    assert status == 202 and body.get("accepted") is True, (status, body)

    def deferred_failure() -> bool:
        target = target_row()
        entry = target["aggregate_state"].get("issue") or {}
        state = debug_state(ctx)
        return (float(entry.get("next_due_at") or 0) > time.time()
                and state["injected"].get("llm_aggregate", 0) >= 1)

    wait_for(deferred_failure, timeout=20,
             what="consolidation failure deferred")
    state = debug_state(ctx)
    assert state["files"]["grape-context/issue/similar.md"] == before_similar
    assert len(state["prs"]) == before_prs
    assert state["injected"].get("llm_aggregate", 0) >= 1, state["injected"]

    def recovered() -> bool:
        state = debug_state(ctx)
        if not state.get("main_sha") or state["main_sha"] != state["rolling_sha"]:
            return False
        if len(aggregate_calls(state)) <= before_agg:
            return False
        target = target_row()
        entry = target["aggregate_state"].get("issue") or {}
        next_due = float(entry.get("next_due_at") or 0)
        return (next_due > time.time() + 3600
                and len(state["prs"]) > before_prs
                and verify_manifest_files(state))

    wait_for(recovered, timeout=30, what="aggregate retry after defer")
    check("consolidation-failure-retry")


def step_governance_repair(ctx: ssl.SSLContext) -> None:
    log("step: governance detects tampered files and repairs unit + aggregate")
    before = debug_state(ctx)
    before_extract = len(extract_calls(before, "跨租户"))
    before_prs = len(before["prs"])
    tampered_unit = "TAMPERED UNIT\n"
    tampered_agg = "TAMPERED AGG\n"
    tamper_file(ctx, "grape-context/issue/app-issue-1/abstract.md", tampered_unit)
    tamper_file(ctx, "grape-context/issue/similar.md", tampered_agg)
    tampered = debug_state(ctx)
    assert tampered["files"]["grape-context/issue/app-issue-1/abstract.md"] == tampered_unit
    assert tampered["files"]["grape-context/issue/similar.md"] == tampered_agg

    status, body = admin("POST", "/api/grape-context/governance/inspect",
                         {"target_key": TARGET})
    assert status == 202 and body.get("accepted") is True, (status, body)

    def repaired() -> bool:
        state = debug_state(ctx)
        if not state.get("main_sha") or state["main_sha"] != state["rolling_sha"]:
            return False
        abstract = state["files"].get("grape-context/issue/app-issue-1/abstract.md", "")
        similar = state["files"].get("grape-context/issue/similar.md", "")
        if "TAMPERED" in abstract or "TAMPERED" in similar:
            return False
        if len(extract_calls(state, "跨租户")) <= before_extract:
            return False
        if len(state["prs"]) <= before_prs:
            return False
        if not verify_manifest_files(state):
            return False
        target = target_row()
        entry = target["aggregate_state"].get("issue") or {}
        if float(entry.get("next_due_at") or 0) <= time.time() + 3600:
            return False
        manifest = manifest_of(state)
        return similar.count("- app-issue-") == len(manifest.get("entries", {}))

    wait_for(repaired, timeout=35, interval=0.5, what="governance repair")
    state = debug_state(ctx)
    assert "Issue 1 摘要" in state["files"]["grape-context/issue/app-issue-1/abstract.md"]
    check("governance-tamper-repair")


def step_evolution(ctx: ssl.SSLContext) -> None:
    log("step: evolution decisions, fail-closed manifest, incremental rebuild")
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET})
    assert status == 200 and body.get("action") == "noop", body
    state = debug_state(ctx)
    entries = sorted(manifest_of(state)["entries"].keys())
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET, "change": {"full_rebuild": True}})
    assert status == 200 and body.get("action") == "full_rebuild", body
    for change in ({"render_format": True}, {"new_fields": True}, {"kind_version": True}):
        status, body = admin("POST", "/api/grape-context/evolution/decide",
                             {"target_key": TARGET, "change": change})
        assert status == 200 and body.get("action") == "incremental", body
        assert sorted(body.get("units") or []) == entries, body
    check("evolution-decisions")

    original_manifest_text = debug_state(ctx)["files"]["grape-context/manifest.json"]
    bad_manifest = json.loads(original_manifest_text)
    bad_manifest["schema_version"] = 999
    bad_text = json.dumps(bad_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tampered = tamper_file(ctx, "grape-context/manifest.json", bad_text)
    tampered_sha = tampered["main_sha"]
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET})
    assert status == 200 and body.get("action") == "fail_closed", body
    assert "schema_version" in str(body.get("reason") or ""), body
    before_prs = len(debug_state(ctx)["prs"])
    status, body = refresh("app-issue-1", wait=True)
    assert status == 200 and body.get("accepted") is True, body
    row = wait_for(
        lambda: (lambda r: r if (r and r["state"] == "failed"
                                 and "schema_version" in r["last_error"]) else None)(
            unit_row("app-issue-1")),
        timeout=15, what="fail-closed manifest work state")
    state = debug_state(ctx)
    assert state["main_sha"] == tampered_sha, (state["main_sha"], tampered_sha)
    assert json.loads(state["files"]["grape-context/manifest.json"])["schema_version"] == 999
    assert len(state["prs"]) == before_prs
    check("evolution-fail-closed")

    tamper_file(ctx, "grape-context/manifest.json", original_manifest_text)
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET})
    assert status == 200 and body.get("action") == "noop", body
    wait_for(lambda: unit_row("app-issue-1") is None, timeout=25,
             what="work removal after manifest restore")
    state = debug_state(ctx)
    assert verify_manifest_files(state)
    check("evolution-fail-closed-restore")


def step_debounce(ctx: ssl.SSLContext) -> None:
    log("step: min regeneration interval coalesces and force bypasses")
    update_config(min_regeneration_interval=30)
    try:
        set_failures(ctx, get_issue=1)
        status, body = webhook(issue_event(7))
        assert status == 200, body
        row = wait_for(
            lambda: (lambda r: r if (r and r["state"] == "failed"
                                     and r["attempts"] == 1) else None)(
                unit_row("app-issue-7")),
            timeout=15, what="issue 7 failure row")
        updated_at = row["updated_at"]
        status, body = webhook(issue_event(7))
        assert status == 200, body
        time.sleep(0.2)
        row2 = unit_row("app-issue-7")
        assert row2 and row2["state"] == "failed" and row2["attempts"] == 1, row2
        assert row2["updated_at"] == updated_at, (row2, updated_at)
        status, body = refresh("app-issue-7", force=True, wait=True)
        assert status == 200 and body.get("accepted") is True, body

        def published(state: dict) -> bool:
            manifest = manifest_of(state)
            text = state["files"].get("grape-context/issue/app-issue-7/issue.md", "")
            return bool(manifest and "app-issue-7" in manifest.get("entries", {})
                        and "最小刷新间隔合并场景" in text
                        and verify_manifest_files(state))

        state = wait_state(ctx, published, what="issue 7 force publish")
        assert len(extract_calls(state, "最小刷新间隔")) == 1, state["llm_calls"]
        assert state["injected"].get("get_issue", 0) >= 1, state["injected"]
    finally:
        update_config(min_regeneration_interval=0)
    check("min-interval-debounce-and-force")


def step_evolution_fingerprint(ctx: ssl.SSLContext) -> None:
    log("step: configuration fingerprint change triggers incremental rebuild")
    status, target = admin("GET", TARGET_PATH)
    assert status == 200
    sources = target["sources"]
    before = debug_state(ctx)
    before_fp = manifest_of(before)["sources_fingerprint"]
    before_extract = len(extract_calls(before))
    before_prs = len(before["prs"])
    entries = len(manifest_of(before)["entries"])
    extra = {"short_name": "extra", "provider": "e2e",
             "owner": "owner", "repo": "other", "kind": "issue"}
    status, body = put_target(sources + [extra], enabled=True)
    assert status == 200, body
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET})
    assert status == 200 and body.get("action") == "incremental", body
    assert body.get("reason") == "sources_fingerprint", body

    def rebuilt() -> bool:
        state = debug_state(ctx)
        manifest = manifest_of(state)
        if not manifest or not state.get("main_sha") or state["main_sha"] != state["rolling_sha"]:
            return False
        if manifest["sources_fingerprint"] == before_fp:
            return False
        if len(extract_calls(state)) < before_extract + entries:
            return False
        if len(state["prs"]) <= before_prs:
            return False
        return verify_manifest_files(state)

    wait_for(rebuilt, timeout=35, interval=0.5, what="incremental evolution publish")
    state = debug_state(ctx)
    assert len(extract_calls(state)) == before_extract + entries, state["llm_calls"]
    status, body = admin("POST", "/api/grape-context/evolution/decide",
                         {"target_key": TARGET})
    assert status == 200 and body.get("action") == "noop", body
    check("evolution-fingerprint-incremental")


def step_source_deletion(ctx: ssl.SSLContext) -> None:
    log("step: source deletion drops work without mirroring removal")
    wait_quiet(ctx)
    before = debug_state(ctx)
    before_file = before["files"]["grape-context/issue/app-issue-2/issue.md"]
    before_entry = manifest_of(before)["entries"]["app-issue-2"]
    before_main = before["main_sha"]
    before_prs = len(before["prs"])
    update_issue(ctx, 2, hidden=True)
    status, body = refresh("app-issue-2", wait=True)
    assert status == 200 and body.get("accepted") is True, body
    wait_for(lambda: unit_row("app-issue-2") is None, timeout=15,
             what="hidden issue work drop")
    state = debug_state(ctx)
    assert state["main_sha"] == before_main
    assert state["files"]["grape-context/issue/app-issue-2/issue.md"] == before_file
    assert manifest_of(state)["entries"]["app-issue-2"] == before_entry
    assert len(state["prs"]) == before_prs
    status, body = admin("POST", "/api/grape-context/governance/inspect",
                         {"target_key": TARGET})
    assert status == 202 and body.get("accepted") is True, (status, body)
    status, body = webhook(issue_event(999))
    assert status == 200, body
    wait_for(lambda: unit_row("app-issue-999") is None, timeout=15,
             what="missing issue drop")
    state = debug_state(ctx)
    assert "grape-context/issue/app-issue-999/issue.md" not in state["files"]
    assert len(state["prs"]) == before_prs
    check("source-deletion-not-mirrored")


def step_worker_backend(ctx: ssl.SSLContext) -> None:
    log("step: worker extractor backend enqueue and task result read")
    worker_cfg = dict(CONFIG.get("worker") or {})
    update_config(extractor_backend="worker", worker=worker_cfg)
    try:
        before_llm = len(extract_calls(debug_state(ctx)))
        status, body = webhook(issue_event(8))
        assert status == 200, body

        def published(state: dict) -> bool:
            manifest = manifest_of(state)
            text = state["files"].get("grape-context/issue/app-issue-8/issue.md", "")
            return bool(manifest and "app-issue-8" in manifest.get("entries", {})
                        and "Worker 抽取后端任务执行场景" in text
                        and verify_manifest_files(state))

        state = wait_state(ctx, published, what="worker backend unit publish", timeout=35)
        assert "验证 worker 抽取后端通过真实任务表入队并回读结果" in state["files"][
            "grape-context/issue/app-issue-8/issue.md"]
        worker_calls = state.get("worker_calls", [])
        assert any(c.get("kind") == "extract" and "Worker 抽取后端" in str(c.get("title") or "")
                   for c in worker_calls), worker_calls
        assert len(extract_calls(state)) == before_llm, state["llm_calls"]
        rows = db_tsv(
            "SELECT status, LENGTH(COALESCE(result_text, '')) FROM agent_tasks "
            "WHERE event_type='grape_context_extract' ORDER BY created_at DESC LIMIT 1")
        assert rows and rows[0][0] == "completed" and int(rows[0][1] or 0) > 10, rows
        check("worker-extract-backend")

        before_llm_agg = len(aggregate_calls(state))
        status, body = admin("POST", "/api/grape-context/consolidate",
                             {"target_key": TARGET, "kind": "issue"})
        assert status == 202 and body.get("accepted") is True, (status, body)

        def consolidated() -> bool:
            state_now = debug_state(ctx)
            if not state_now.get("main_sha") or state_now["main_sha"] != state_now["rolling_sha"]:
                return False
            manifest = manifest_of(state_now)
            if not manifest:
                return False
            text = state_now["files"].get("grape-context/issue/similar.md", "")
            if not (text.count("## ") == 1
                    and text.count("- app-issue-") == len(manifest.get("entries", {}))):
                return False
            if len(aggregate_calls(state_now)) != before_llm_agg:
                return False
            if not any(c.get("kind") == "aggregate" for c in state_now.get("worker_calls", [])):
                return False
            return verify_manifest_files(state_now)

        wait_for(consolidated, timeout=35, interval=0.5, what="worker aggregate publish")
        check("worker-aggregate-backend")
    finally:
        update_config(extractor_backend="llm")


def step_concurrency_stale_generation(ctx: ssl.SSLContext) -> None:
    log("step: concurrent source change during generation does not overwrite newer work")
    mock_delay(ctx, extract=2.0)
    status, body = webhook(issue_event(9))
    assert status == 200, body
    wait_for(lambda: debug_state(ctx).get("in_flight", {}).get("extract", 0) >= 1,
             timeout=15, what="extract in flight")
    update_issue(ctx, 9, title="并发更新场景 v2",
                 body="并发更新场景内容 v2。\n第二行 v2。",
                 updated_at="2026-12-20T12:00:00Z")
    status, body = webhook(issue_event(9))
    assert status == 200, body

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        text = state["files"].get("grape-context/issue/app-issue-9/issue.md", "")
        return bool(manifest and "app-issue-9" in manifest.get("entries", {})
                    and "并发更新场景内容 v2" in text
                    and verify_manifest_files(state))

    wait_state(ctx, published, what="newest snapshot after concurrent generation", timeout=35)
    wait_for(lambda: not debug_state(ctx).get("in_flight"), timeout=15,
             what="stale extraction drain")
    wait_for(lambda: unit_row("app-issue-9") is None, timeout=20,
             what="concurrent generation queue drained")
    state = debug_state(ctx)
    text = state["files"]["grape-context/issue/app-issue-9/issue.md"]
    assert "并发更新场景内容 v2" in text, text
    assert "并发更新场景初始内容 v1" not in text, text
    assert verify_manifest_files(state)
    assert len(extract_calls(state, "并发更新")) >= 2, state["llm_calls"]
    check("concurrency-stale-generation")


def step_concurrency_stale_skip(ctx: ssl.SSLContext) -> None:
    log("step: concurrent source change during unchanged skip keeps the newer trigger")
    mock_delay(ctx, get_issue=2.0)
    status, body = webhook(issue_event(9))
    assert status == 200, body
    wait_for(lambda: debug_state(ctx).get("in_flight", {}).get("get_issue", 0) >= 1,
             timeout=15, what="get_issue in flight")
    update_issue(ctx, 9, title="并发更新场景 v3",
                 body="并发更新场景内容 v3。\n第三行 v3。",
                 updated_at="2026-12-20T12:01:00Z")
    status, body = webhook(issue_event(9))
    assert status == 200, body

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        text = state["files"].get("grape-context/issue/app-issue-9/issue.md", "")
        return bool(manifest and "app-issue-9" in manifest.get("entries", {})
                    and "并发更新场景内容 v3" in text
                    and verify_manifest_files(state))

    wait_state(ctx, published, what="v3 snapshot after concurrent skip", timeout=35)
    wait_for(lambda: not debug_state(ctx).get("in_flight"), timeout=15,
             what="stale skip fetch drain")
    wait_for(lambda: unit_row("app-issue-9") is None, timeout=20,
             what="concurrent skip queue drained")
    state = debug_state(ctx)
    text = state["files"]["grape-context/issue/app-issue-9/issue.md"]
    assert "并发更新场景内容 v3" in text, text
    assert "内容 v2" not in text, text
    assert verify_manifest_files(state)
    check("concurrency-stale-skip")


def step_concurrency_ingress_and_scan(ctx: ssl.SSLContext) -> None:
    log("step: concurrent webhook, refresh and due-scan across processes")
    results: list[tuple[str, int, dict]] = []
    lock = threading.Lock()

    def record(name: str, status: int, body):
        with lock:
            results.append((name, status, body if isinstance(body, dict) else {"raw": body}))

    def do_webhook(num: int):
        status, body = webhook(issue_event(num))
        record(f"webhook-{num}", status, body)

    def do_refresh(num: int):
        status, body = refresh(f"app-issue-{num}")
        record(f"refresh-{num}", status, body)

    def do_scan(idx: int):
        status, body = admin("POST", "/api/grape-context/due-scan")
        record(f"scan-{idx}", status, body)

    threads = []
    for number in (10, 11, 12):
        threads.append(threading.Thread(target=do_webhook, args=(number,)))
        threads.append(threading.Thread(target=do_refresh, args=(number,)))
    for idx in range(5):
        threads.append(threading.Thread(target=do_scan, args=(idx,)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=40)
    assert len(results) == len(threads), results
    for name, status, body in results:
        if name.startswith("scan-"):
            assert status == 202 and body.get("accepted") is True, (name, status, body)
        else:
            assert status == 200, (name, status, body)
            if name.startswith("refresh-"):
                assert body.get("accepted") is True, (name, body)

    def published(state: dict) -> bool:
        manifest = manifest_of(state)
        if not manifest:
            return False
        for number in (10, 11, 12):
            if f"app-issue-{number}" not in manifest.get("entries", {}):
                return False
        return verify_manifest_files(state)

    state = wait_state(ctx, published, what="concurrent ingress publish", timeout=40)
    for number in (10, 11, 12):
        text = state["files"][f"grape-context/issue/app-issue-{number}/issue.md"]
        assert f"并发入队场景内容" in text
        wait_for(lambda n=number: unit_row(f"app-issue-{n}") is None,
                 timeout=20, what=f"concurrent ingress queue drained {number}")
    assert all(pr.get("merged") for pr in state["prs"]), state["prs"]
    check("concurrency-ingress-and-due-scan")


def step_concurrency_consolidate(ctx: ssl.SSLContext) -> None:
    log("step: concurrent consolidation requests keep aggregate and manifest consistent")
    mock_delay(ctx, aggregate=1.0)
    results: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def do_consolidate():
        status, body = admin("POST", "/api/grape-context/consolidate",
                             {"target_key": TARGET, "kind": "issue"})
        with lock:
            results.append((status, body if isinstance(body, dict) else {"raw": body}))

    threads = [threading.Thread(target=do_consolidate) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=40)
    assert len(results) == 5, results
    for status, body in results:
        assert status == 202 and body.get("accepted") is True, (status, body)

    def settled() -> bool:
        state = debug_state(ctx)
        if not state.get("main_sha") or state["main_sha"] != state["rolling_sha"]:
            return False
        manifest = manifest_of(state)
        if not manifest:
            return False
        text = state["files"].get("grape-context/issue/similar.md", "")
        entry = manifest.get("aggregates", {}).get("issue") or {}
        target = target_row()
        agg = (target.get("aggregate_state") or {}).get("issue") or {}
        return (text.count("## ") == 1
                and text.count("- app-issue-") == len(manifest.get("entries", {}))
                and float(agg.get("next_due_at") or 0) > time.time() + 3600
                and entry.get("groups")
                and verify_manifest_files(state)
                and all(pr.get("merged") for pr in state["prs"]))

    wait_for(settled, timeout=35, interval=0.5, what="concurrent consolidation settle")
    check("concurrency-consolidation")


def step_asset_limit(ctx: ssl.SSLContext) -> None:
    log("step: image count cap skips excess asset downloads")
    update_config(asset_max_images=2)
    try:
        status, body = webhook(issue_event(14))
        assert status == 200, body

        def published(state: dict) -> bool:
            manifest = manifest_of(state)
            text = state["files"].get("grape-context/issue/app-issue-14/issue.md", "")
            return bool(manifest and "app-issue-14" in manifest.get("entries", {})
                        and "图片数量上限场景" in text
                        and verify_manifest_files(state))

        state = wait_state(ctx, published, what="asset cap publish", timeout=35)
        text = state["files"]["grape-context/issue/app-issue-14/issue.md"]
        assert "获取失败（resolved address is not allowed）" in text, text
        assert "获取失败（host is not allowed）" in text, text
        assert text.count("获取失败（image count limit exceeded）") == 2, text
    finally:
        update_config(asset_max_images=8)
    check("asset-count-cap")


def step_final_integrity(ctx: ssl.SSLContext) -> None:
    log("step: final manifest integrity and log secret checks")
    state = debug_state(ctx)
    manifest = manifest_of(state)
    assert manifest and verify_manifest_files(state)
    assert manifest["schema_version"] == 1
    assert manifest["kind_versions"]["issue"] == 1
    assert all(pr.get("merged") for pr in state["prs"]), state["prs"]
    index_rows = db_tsv("SHOW INDEX FROM grape_t_grape_context_unit")
    index_names = {row[2] for row in index_rows if len(row) > 2}
    assert {"idx_gc_unit_due", "idx_gc_unit_due_global", "idx_gc_unit_ready"} <= index_names, index_names
    logs = compose("logs", capture=True, check=False).stdout or ""
    secrets_to_check = [
        API_TOKEN, ADMIN_TOKEN, RUNTIME["webhook_secret"], RUNTIME["llm_key"],
        RUNTIME["jwt"], RUNTIME["enc"], RUNTIME["admin_password"],
        DB_PASSWORD, ROOT_PASSWORD,
    ]
    for secret in secrets_to_check:
        assert secret and secret not in logs, "secret leaked into container logs"
    assert "grape-context llm request" in logs, "missing LLM interface log"
    assert "grape-context due scan" in logs, "missing due-scan log"
    assert "grape-context publish succeeded" in logs, "missing publish log"
    metrics_text = compose(
        "exec", "-T", "mgmt", "curl", "-fsS", "http://127.0.0.1:9090/metrics",
        capture=True).stdout or ""
    for metric_name in (
            "grape_context_queue_depth",
            "grape_context_queue_oldest_age_seconds",
            "grape_context_due_scan_total",
            "grape_context_due_scan_duration_seconds",
            "grape_context_evaluate_total",
            "grape_context_publish_total",
            "grape_context_publish_retries_scheduled_total"):
        assert metric_name in metrics_text, f"missing metric {metric_name}"
    purge_ok_samples = [
        line for line in metrics_text.splitlines()
        if line.startswith("grape_context_webhook_purge_total{")
        and 'result="ok"' in line
        and float(line.rsplit(" ", 1)[1]) > 0
    ]
    assert purge_ok_samples, (
        "grape_context_webhook_purge_total has no result=ok sample "
        "(collector registered but purge never recorded)")
    audit_types = {
        row[0] for row in db_tsv(
            "SELECT DISTINCT event_type FROM audit_logs "
            "WHERE event_type LIKE 'grape_context%'")
    }
    expected_audit = {
        "grape_context_target_update",
        "grape_context_unit_refresh",
        "grape_context_due_scan",
        "grape_context_consolidate",
        "grape_context_governance_inspect",
        "grape_context_evolution_decide",
    }
    assert expected_audit <= audit_types, audit_types
    audit_detail = db_tsv(
        "SELECT detail FROM audit_logs "
        "WHERE event_type='grape_context_target_update' ORDER BY seq DESC LIMIT 1")
    assert audit_detail and '"result": "ok"' in audit_detail[0][0], audit_detail
    result = {
        "target_key": TARGET,
        "checks": CHECKS,
        "units": sorted(manifest["entries"].keys()),
        "prs": len(state["prs"]),
        "llm_calls": state["llm_calls"],
        "files": sorted(state["files"].keys()),
        "main_sha": state["main_sha"],
        "injected": state["injected"],
    }
    (WORK_DIR / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log("PASS")
    for name in CHECKS:
        log(f"  check: {name}")
    log(f"  units={result['units']} prs={result['prs']}")
    for path in result["files"]:
        log(f"  published: {path}")
    check("final-integrity")


def main() -> int:
    global API_TOKEN, ADMIN_TOKEN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-build", action="store_true", help="reuse existing e2e images")
    parser.add_argument("--keep", action="store_true", help="leave the stack and .work for inspection")
    args = parser.parse_args()

    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    write_certs()
    write_env()
    init_config()
    if not args.skip_build:
        build_images()

    log("starting isolated compose stack")
    compose("down", "-v", check=False)
    compose("up", "-d", "--wait")

    API_TOKEN = seed_api_key()
    wait_admin(API_TOKEN)
    ADMIN_TOKEN = admin_login()
    wait_tcp("127.0.0.1", 39082)
    wait_tcp("127.0.0.1", 39443)
    cert_ctx = ssl.create_default_context(cafile=str(WORK_DIR / "certs" / "ca.pem"))
    wait_for(lambda: debug_state(cert_ctx).get("main_sha"), what="mock server")
    wait_for(lambda: debug_state(cert_ctx).get("worker_ready"), timeout=30,
             what="mock worker simulator")

    step_auth_and_validation(cert_ctx)
    first_state = step_issue1_publish(cert_ctx)
    step_duplicate_skip(cert_ctx, first_state)
    step_issue2_and_consolidate(cert_ctx)
    step_force_refresh(cert_ctx)
    step_source_change(cert_ctx)
    step_transient_source_and_disabled(cert_ctx)
    step_llm_transient(cert_ctx)
    step_publish_conflict(cert_ctx)
    step_lock_busy(cert_ctx)
    step_lock_renewal(cert_ctx)
    step_consolidation_failure(cert_ctx)
    step_governance_repair(cert_ctx)
    step_evolution(cert_ctx)
    step_debounce(cert_ctx)
    step_evolution_fingerprint(cert_ctx)
    step_source_deletion(cert_ctx)
    step_worker_backend(cert_ctx)
    step_concurrency_stale_generation(cert_ctx)
    step_concurrency_stale_skip(cert_ctx)
    step_concurrency_ingress_and_scan(cert_ctx)
    step_concurrency_consolidate(cert_ctx)
    step_asset_limit(cert_ctx)
    step_final_integrity(cert_ctx)
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    keep = "--keep" in args
    rc = 1
    try:
        rc = main()
    except Exception as exc:
        log(f"FAIL: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        show_diagnostics()
    finally:
        if rc == 0 and not keep:
            cleanup_success()
            log("cleaned compose stack, volumes, e2e images and .work")
        elif rc == 0 and keep:
            print(f"[e2e] stack kept running; inspect with: docker compose "
                  f"--env-file {WORK_DIR / 'env'} -p {PROJECT} -f {COMPOSE_FILE} ps",
                  flush=True)
        elif not keep:
            print(f"[e2e] stack left running for inspection; clean up with: "
                  f"docker compose --env-file {WORK_DIR / 'env'} -p {PROJECT} "
                  f"-f {COMPOSE_FILE} down -v", flush=True)
    sys.exit(rc)
