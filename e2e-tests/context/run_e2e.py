#!/usr/bin/env python3
"""End-to-end runner for the context stack.

Starts the compose stack from compose.e2e.yaml (MySQL, mock Git/LLM, mgmt and
event processes), seeds users/repository/credentials, drives a signed webhook
into context ingestion, and exercises the ACI HTTP surface and governance
paths.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = Path(__file__).resolve().parent / "compose.e2e.yaml"
PROJECT = os.environ.get("CONTEXT_E2E_PROJECT", "context-e2e")
MYSQL_CONTAINER = os.environ.get("CONTEXT_E2E_MYSQL_CONTAINER", "context-e2e-mysql-1")
MYSQL_PORT = int(os.environ.get("CONTEXT_E2E_MYSQL_PORT", "13306"))
MGMT_PORT = int(os.environ.get("CONTEXT_E2E_MGMT_PORT", "18081"))
EVENT_PORT = int(os.environ.get("CONTEXT_E2E_EVENT_PORT", "18082"))
DB_NAME = os.environ.get("MYSQL_DATABASE", "context_e2e")
MYSQL_ROOT_PASSWORD = os.environ.get("MYSQL_ROOT_PASSWORD", "")
MYSQL_USER = os.environ.get("MYSQL_USER", "grape")
MYSQL_PASSWORD = os.environ.get("MYSQL_PASSWORD", "")


def _generated_secret() -> str:
    return secrets.token_urlsafe(24)


def _generated_db_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()

TOKEN_U1 = "grape_ctxe2eu1token"
TOKEN_U2 = "grape_ctxe2eu2token"
TOKEN_U3 = "grape_ctxe2eu3token"
SCOPE = "repo:gitcode:acme/demo"
ORG_ID = "ctx-e2e-org"
ORG_SCOPE = f"org:{ORG_ID}"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _compose_env() -> dict:
    env = dict(os.environ)
    configs = env.get("CONTEXT_E2E_CONFIGS_DIR")
    if not configs:
        configs = tempfile.mkdtemp(prefix="context-e2e-configs-")
        os.chmod(configs, 0o755)
        shutil.copytree(ROOT / "configs", Path(configs) / "configs")
        configs = str(Path(configs) / "configs")
        env["CONTEXT_E2E_CONFIGS_DIR"] = configs
        env["_CONTEXT_E2E_TMP_CONFIGS"] = configs
        for root, _dirs, files in os.walk(configs):
            os.chmod(root, 0o777)
            for name in files:
                os.chmod(os.path.join(root, name), 0o666)
        card = Path(configs) / "platforms" / "gitcode.json"
        raw = json.loads(card.read_text(encoding="utf-8"))
        raw["host"] = "mocks:19012"
        raw["api_base"] = "http://mocks:19012/api/v5"
        raw["scheme"] = "http"
        raw["download_base"] = "http://mocks:19012"
        card.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    env.setdefault("MYSQL_DATABASE", DB_NAME)
    env.setdefault("MYSQL_ROOT_PASSWORD", MYSQL_ROOT_PASSWORD or _generated_secret())
    env.setdefault("MYSQL_USER", MYSQL_USER)
    env.setdefault("MYSQL_PASSWORD", MYSQL_PASSWORD or _generated_secret())
    env.setdefault("JWT_SECRET", env.get("JWT_SECRET") or _generated_secret())
    env.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                   env.get("GRAPE_DB_ENCRYPTION_KEY") or _generated_db_key())
    env.setdefault("CONTEXT_E2E_MYSQL_PORT", str(MYSQL_PORT))
    env.setdefault("CONTEXT_E2E_MGMT_BIND", f"127.0.0.1:{MGMT_PORT}")
    env.setdefault("CONTEXT_E2E_EVENT_BIND", f"127.0.0.1:{EVENT_PORT}")
    return env


def _compose(env: dict, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), "-p", PROJECT, *args],
        env=env, check=check, text=True, capture_output=True,
    )


def _wait_http(url: str, timeout: float = 240.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status in (200, 403):
                    return
        except urllib.error.HTTPError as exc:
            if exc.code in (200, 403):
                return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError(f"timeout waiting for {url}")


def _wait_mysql(env: dict) -> None:
    deadline = time.time() + 90
    root_pw = env.get("MYSQL_ROOT_PASSWORD", "")
    while time.time() < deadline:
        result = subprocess.run(
            ["docker", "exec", MYSQL_CONTAINER, "mysqladmin", "ping", "-h", "127.0.0.1",
             "-u", "root", f"-p{root_pw}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("MySQL container did not become ready")


def _mysql(env: dict, sql: str) -> None:
    root_pw = env.get("MYSQL_ROOT_PASSWORD", "")
    subprocess.run(
        ["docker", "exec", "-i", MYSQL_CONTAINER, "mysql", "-u", "root",
         f"-p{root_pw}", DB_NAME],
        input=sql, text=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _reset_database(env: dict) -> None:
    sql = (
        f"DROP DATABASE IF EXISTS `{DB_NAME}`; "
        f"CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci; "
        f"GRANT ALL PRIVILEGES ON `{DB_NAME}`.* TO '{MYSQL_USER}'@'%'; FLUSH PRIVILEGES;"
    )
    root_pw = env.get("MYSQL_ROOT_PASSWORD", "")
    subprocess.run(
        ["docker", "exec", MYSQL_CONTAINER, "mysql", "-u", "root", f"-p{root_pw}", "-e", sql],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _seed(env: dict, configs_dir: str) -> None:
    sql = f"""
DELETE FROM user_repos WHERE user_id IN ('u1','u2','u3');
DELETE FROM managed_repos WHERE repo_key='gitcode:acme/demo';
DELETE FROM org_member WHERE org_id='{ORG_ID}';
DELETE FROM organization WHERE id='{ORG_ID}';
DELETE FROM api_tokens WHERE name IN ('ctx-u1','ctx-u2','ctx-u3');
DELETE FROM grape_t_repo_credentials WHERE repo_key='gitcode:acme/demo';
INSERT IGNORE INTO grape_accounts (id, username, status, token_version, password_hash)
 VALUES ('u1','ctxu1',1,0,''),('u2','ctxu2',1,0,''),('u3','ctxu3',1,0,'');
INSERT INTO organization (id, name, slug, owner_id, is_personal)
 VALUES ('{ORG_ID}','Context E2E Org','{ORG_ID}','u1',0);
INSERT INTO org_member (org_id, user_id, role) VALUES ('{ORG_ID}','u1','owner'),('{ORG_ID}','u2','member');
INSERT INTO managed_repos
 (repo_key, repo_owner, repo_name, full_name, webhook_id, webhook_secret, bot_gitcode_token, bot_username, host_user_id, bot_token_status, org_id)
 VALUES ('gitcode:acme/demo','acme','demo','acme/demo',0,'wh-secret-1','vcs-bot-token','my_grape_bot','', '', '{ORG_ID}');
INSERT INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)
 VALUES ('u1','gitcode:acme/demo','acme','demo',1,1),('u2','gitcode:acme/demo','acme','demo',1,1);
INSERT INTO api_tokens (user_id, token_sha256, name, scopes, revoked)
 VALUES ('u1','{_sha256(TOKEN_U1)}','ctx-u1','["public"]',0),
        ('u2','{_sha256(TOKEN_U2)}','ctx-u2','["public"]',0),
        ('u3','{_sha256(TOKEN_U3)}','ctx-u3','["public"]',0);
INSERT INTO grape_t_repo_credentials (id, repo_key, cred_type, value)
 VALUES ('rc-bot-ctx', 'gitcode:acme/demo', 'bot', 'vcs-bot-token');
"""
    _mysql(env, sql)


def _call(method: str, path: str, token: str = TOKEN_U1, body=None, base: str | None = None, headers=None):
    url = (base or f"http://127.0.0.1:{MGMT_PORT}") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read()
            ctype = response.headers.get("content-type", "")
            if ctype.startswith("application/json"):
                return response.status, json.loads(raw)
            return response.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, raw.decode("utf-8", "replace")


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _webhook() -> tuple[int, dict]:
    body = {
        "id": "delivery-ctx-1",
        "action": "open",
        "repository": {"full_name": "acme/demo"},
        "issue": {"number": 88, "iid": 88, "title": "退款重试改用指数退避", "body": "需要指数退避"},
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{EVENT_PORT}/webhook/gitcode",
        data=json.dumps(body).encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "X-GitCode-Token": "wh-secret-1",
            "X-Gitcode-Event": "issues",
            "X-GitCode-Delivery": "delivery-ctx-1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _webhook_close(delivery_id: str) -> tuple[int, dict]:
    body = {
        "id": delivery_id,
        "object_kind": "issue",
        "object_attributes": {
            "iid": 88, "number": 88, "action": "close",
            "title": "退款重试改用指数退避", "description": "需要指数退避",
        },
        "repository": {"full_name": "acme/demo"},
        "project": {"path_with_namespace": "acme/demo"},
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{EVENT_PORT}/webhook/gitcode",
        data=json.dumps(body).encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "X-GitCode-Token": "wh-secret-1",
            "X-GitCode-Event": "Issue Hook",
            "X-GitCode-Delivery": delivery_id,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _webhook_note(delivery_id: str) -> tuple[int, dict]:
    body = {
        "id": delivery_id,
        "object_kind": "note",
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": 88,
            "note": "关闭后补充说明",
        },
        "repository": {"full_name": "acme/demo"},
        "project": {"path_with_namespace": "acme/demo"},
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{EVENT_PORT}/webhook/gitcode",
        data=json.dumps(body).encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "X-GitCode-Token": "wh-secret-1",
            "X-Gitcode-Event": "Note Hook",
            "X-GitCode-Delivery": delivery_id,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _wait_version(version: int) -> dict:
    deadline = time.time() + 120
    while time.time() < deadline:
        status, state = _call("POST", "/api/context/resolve", body={"scope": SCOPE, "clearance": "team"})
        current = state.get("current_version") if isinstance(state, dict) else None
        if status == 200 and current is not None and current >= version:
            return state
        time.sleep(1)
    raise AssertionError(f"context version {version} was not published")


def _wait_knowledge() -> tuple[int, dict]:
    deadline = time.time() + 120
    while time.time() < deadline:
        status, state = _call("POST", "/api/context/resolve", body={"scope": SCOPE, "clearance": "team"})
        current = state.get("current_version") if isinstance(state, dict) else None
        if status == 200 and current is not None:
            k_status, k_read = _call(
                "GET",
                f"/api/context/read?scope={SCOPE}&unit_key=knowledge:issue:88"
                f"&view=summary&version={current}&clearance=team",
            )
            if k_status == 200 and k_read.get("content"):
                return current, k_read
        time.sleep(1)
    raise AssertionError("knowledge unit was not published")


def _wait_api(timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            status, _body = _call("GET", "/api/context/capabilities")
            if status == 200:
                return
        except Exception as exc:
            last_error = exc
        time.sleep(1)
    if last_error is not None:
        raise AssertionError(f"context API did not become ready: {last_error}") from last_error
    raise AssertionError("context API did not become ready")


def _run_checks() -> dict:
    result: dict = {}

    _wait_api()
    status, caps = _call("GET", "/api/context/capabilities")
    _assert(status == 200 and caps.get("max_budget") == 32, "capabilities failed")
    _assert(caps.get("api_version") == "v1" and "v1" in (caps.get("supported_versions") or []), "capabilities missing ACI version")
    result["capabilities"] = status
    result["api_version"] = caps.get("api_version")

    status, bad_version = _call(
        "GET", "/api/context/capabilities", headers={"X-ACI-Version": "v99"}
    )
    _assert(status == 400 and bad_version.get("detail", {}).get("error_code") == "UNSUPPORTED_ACI_VERSION",
            "unsupported ACI version must be 400")

    status, webhook = _webhook()
    _assert(status == 200 and not webhook.get("duplicate"), "webhook ingress failed")
    status, duplicate = _webhook()
    _assert(status == 200 and duplicate.get("duplicate"), "duplicate webhook not detected")
    state = _wait_version(0)
    version = state["current_version"]
    result["version"] = version

    status, search = _call(
        "GET",
        f"/api/context/search?scope={SCOPE}&q=%E9%80%80%E6%AC%BE&version={version}&limit=10&clearance=team",
    )
    _assert(status == 200 and any(a["unit_key"] == "issue:88" for a in search.get("items", [])), "search failed")
    status, read = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=issue:88&view=summary&version={version}&clearance=team",
    )
    _assert(status == 200 and read.get("content") == "退款重试采用指数退避", "read summary failed")
    status, assembled = _call("GET", f"/api/context/assemble?scope={SCOPE}&version={version}&budget=2&clearance=team")
    _assert(status == 200 and len(assembled.get("items", [])) <= 2, "assemble failed")
    status, cited = _call(
        "GET",
        f"/api/context/cite?scope={SCOPE}&unit_key=issue:88&view=summary&version={version}&clearance=team",
    )
    _assert(status == 200 and cited.get("items")
            and any((item.get("claim") or {}).get("statement") == "退款重试改用指数退避"
                    for item in cited.get("items", [])),
            "cite failed")
    status, navigated = _call(
        "GET",
        f"/api/context/navigate?scope={SCOPE}&start=issue:88&version={version}&max_hops=1&clearance=team",
    )
    _assert(status == 200 and any(i["unit_key"] == "issue:88" for i in navigated.get("items", [])), "navigate failed")
    status, _ = _call(
        "GET",
        f"/api/context/materialize?scope={SCOPE}&unit_key=issue:88&view=summary&version={version}"
        f"&content_hash={read['artifact']['content_hash']}&clearance=team",
    )
    _assert(status == 200, "materialize failed")
    status, verified = _call("GET", f"/api/context/verify?scope={SCOPE}&version={version}&clearance=team")
    _assert(status == 200 and verified.get("well_formed") and verified.get("manifest_hash_matches"), "verify failed")
    status, changed = _call("GET", f"/api/context/changes?scope={SCOPE}&since_version=-1&clearance=team")
    _assert(status == 200 and version in changed.get("versions", []), "changes failed")
    status, audit = _call("GET", f"/api/context/audit?scope={SCOPE}&limit=50&clearance=team")
    _assert(status == 200 and audit.get("items"), "audit failed")
    status, access = _call("GET", f"/api/context/access?scope={SCOPE}&limit=50&clearance=team")
    _assert(status == 200 and access.get("items"), "access ledger failed")
    ops = {item.get("operation") for item in access.get("items", [])}
    _assert({"read", "search"} <= ops, f"access ledger missing read operations: {sorted(ops)}")
    read_item = next(
        (item for item in access.get("items", [])
         if item.get("operation") == "read" and item.get("unit_key") == "issue:88"
         and item.get("view") == "summary" and item.get("outcome") == "found"),
        None,
    )
    _assert(read_item and read_item.get("result_count") == 1, "access ledger read detail missing")
    status, evidence = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=issue:88&view=evidence&version={version}&clearance=team",
    )
    _evidence_doc = json.loads(evidence.get("content", "{}"))
    _assert(status == 200
            and any(c.get("id") == "claim:issue:88:1"
                    and c.get("statement") == "退款重试改用指数退避"
                    for c in (_evidence_doc.get("claims") or [])),
            "issue evidence artifact failed")
    status, issue_claim = _call(
        "POST", "/api/context/claim-state",
        body={
            "scope": SCOPE, "base": version, "idem_key": "issue-claim-contradicted",
            "claim_id": "claim:issue:88:1", "state": "contradicted",
            "reason": "contradicted by review", "clearance": "team",
        },
    )
    _assert(status == 200 and issue_claim.get("outcome") == "ok", "issue claim contradiction failed")
    version = issue_claim["version"]

    status, close_event = _webhook_close("delivery-ctx-close-1")
    _assert(status == 200, f"issue close webhook failed: {close_event}")
    knowledge_version, _knowledge_read = _wait_knowledge()
    version = knowledge_version
    status, note_event = _webhook_note("delivery-ctx-note-1")
    _assert(status == 200, f"issue note webhook failed: {note_event}")
    time.sleep(2)
    status, state_after_note = _call(
        "POST", "/api/context/resolve", body={"scope": SCOPE, "clearance": "team"})
    _assert(status == 200 and state_after_note.get("current_version") == version,
            "note webhook triggered knowledge extraction")
    status, knowledge_evidence = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=knowledge:issue:88"
        f"&view=evidence&version={version}&clearance=team",
    )
    _knowledge_doc = json.loads(knowledge_evidence.get("content", "{}"))
    _assert(status == 200
            and any(c.get("id") == "claim:knowledge:issue:88:1"
                    and c.get("statement") == "退款重试改用指数退避并记录重试次数"
                    for c in (_knowledge_doc.get("knowledge") or [])),
            "knowledge evidence artifact failed")
    status, knowledge_cited = _call(
        "GET",
        f"/api/context/cite?scope={SCOPE}&unit_key=knowledge:issue:88"
        f"&view=summary&version={version}&clearance=team",
    )
    _assert(status == 200 and knowledge_cited.get("items"), "knowledge cite failed")
    status, knowledge_overview = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=knowledge:issue:88"
        f"&view=overview&version={version}&clearance=team",
    )
    _assert(status == 200 and knowledge_overview.get("content"),
            "knowledge overview failed")

    status, upload = _call(
        "POST", "/api/context/upload",
        body={
            "scope": SCOPE, "unit_key": "doc:manual", "title": "排障手册",
            "content": "排障手册内容", "visibility": "team", "idem_key": "upload-1",
            "clearance": "team",
        },
    )
    _assert(status == 200 and upload.get("outcome") == "ok", "upload failed")
    status, replay = _call(
        "POST", "/api/context/upload",
        body={
            "scope": SCOPE, "unit_key": "doc:manual", "title": "排障手册",
            "content": "排障手册内容", "visibility": "team", "idem_key": "upload-1",
            "clearance": "team",
        },
    )
    _assert(status == 200 and replay.get("version") == upload.get("version"), "upload replay failed")
    status, changed = _call(
        "POST", "/api/context/upload",
        body={
            "scope": SCOPE, "unit_key": "doc:manual", "title": "排障手册",
            "content": "另一份内容", "visibility": "team", "idem_key": "upload-1",
            "clearance": "team",
        },
    )
    _assert(status == 400 and changed.get("detail", {}).get("outcome") == "invalid", "idempotency conflict failed")
    uploaded_version = upload["version"]
    status, read_upload = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=doc:manual&view=source&version={uploaded_version}&clearance=team",
    )
    _assert(status == 200, "uploaded read failed")
    uploaded_hash = read_upload["artifact"]["content_hash"]

    status, approval = _call(
        "POST", "/api/context/approvals/request",
        body={"scope": SCOPE, "approval_id": "ap-redact-1", "action": "redact", "target_hash": uploaded_hash, "clearance": "team"},
    )
    _assert(status == 200 and approval.get("state") == "pending", "approval request failed")
    status, self_approve = _call(
        "POST", "/api/context/approvals/approve",
        body={"scope": SCOPE, "approval_id": "ap-redact-1", "clearance": "team"},
    )
    _assert(status == 403, "self approval must be denied")
    status, approved = _call(
        "POST", "/api/context/approvals/approve", token=TOKEN_U2,
        body={"scope": SCOPE, "approval_id": "ap-redact-1", "clearance": "team"},
    )
    _assert(status == 200 and approved.get("state") == "approved", "reviewer approval failed")
    status, redact = _call(
        "POST", "/api/context/redact",
        body={
            "scope": SCOPE, "base": uploaded_version, "idem_key": "redact-1",
            "content_hash": uploaded_hash, "approval_id": "ap-redact-1",
            "reason": "sensitive", "clearance": "team",
        },
    )
    _assert(status == 200 and redact.get("outcome") == "ok", "redact failed")
    redacted_version = redact["version"]
    status, redacted_read = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=doc:manual&view=source&version={redacted_version}&clearance=team",
    )
    _assert(status == 404, "redacted artifact must not be readable")

    status, _ = _call(
        "POST", "/api/context/approvals/request",
        body={"scope": SCOPE, "approval_id": "ap-restore-1", "action": "restore_redaction", "target_hash": uploaded_hash, "clearance": "team"},
    )
    status, _ = _call(
        "POST", "/api/context/approvals/approve", token=TOKEN_U2,
        body={"scope": SCOPE, "approval_id": "ap-restore-1", "clearance": "team"},
    )
    status, restore = _call(
        "POST", "/api/context/restore-redaction",
        body={
            "scope": SCOPE, "base": redacted_version, "idem_key": "restore-1",
            "content_hash": uploaded_hash, "approval_id": "ap-restore-1",
            "reason": "rewritten", "clearance": "team",
        },
    )
    _assert(status == 200 and restore.get("outcome") == "ok", "restore failed")
    restored_version = restore["version"]
    status, restored_read = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=doc:manual&view=source&version={restored_version}&clearance=team",
    )
    _assert(status == 200 and restored_read.get("content") == "排障手册内容", "restored read failed")

    status, claim = _call(
        "POST", "/api/context/claim-state",
        body={
            "scope": SCOPE, "base": restored_version, "idem_key": "claim-1",
            "claim_id": "claim:upload:doc:manual", "state": "contradicted",
            "reason": "test", "clearance": "team",
        },
    )
    _assert(status == 200 and claim.get("outcome") == "ok", "claim transition failed")
    status, direct = _call(
        "POST", "/api/context/claim-state",
        body={
            "scope": SCOPE, "base": claim["version"], "idem_key": "claim-2",
            "claim_id": "claim:upload:doc:manual", "state": "active",
            "reason": "direct", "clearance": "team",
        },
    )
    _assert(status == 403, "claim active without approval must be denied")

    status, _ = _call("POST", "/api/context/resolve", token=TOKEN_U3, body={"scope": SCOPE, "clearance": "team"})
    state = _call("POST", "/api/context/resolve", body={"scope": SCOPE, "clearance": "team"})[1]
    _assert(state.get("current_version") is not None, "u3 resolve leaked or failed")
    status, u3_read = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=issue:88&view=summary&version={version}&clearance=team",
        token=TOKEN_U3,
    )
    _assert(status == 404, "non-member read must be 404")
    status, u3_upload = _call(
        "POST", "/api/context/upload", token=TOKEN_U3,
        body={"scope": SCOPE, "unit_key": "doc:u3", "title": "x", "content": "x", "visibility": "team", "idem_key": "u3-1", "clearance": "team"},
    )
    _assert(status == 403, "non-member upload must be 403")

    status, stage_denied = _call("POST", "/api/context/stage", body={"scope": SCOPE, "content": "staged content", "clearance": "team"})
    _assert(status == 403, "stage must be denied for ordinary callers")
    status, publish_denied = _call(
        "POST", "/api/context/publish",
        body={"scope": SCOPE, "base": None, "idem_key": "pub-denied-1",
              "content_hash": "not-the-hash",
              "manifest": {"version": 0, "scope": SCOPE, "ceiling": "org",
                           "artifacts": [], "claims": [], "citations": [], "edges": []},
              "clearance": "team"},
    )
    _assert(status == 403, "publish must be denied for ordinary callers")
    status, cite_missing = _call(
        "GET",
        f"/api/context/cite?scope={SCOPE}&unit_key=does:notexist&view=source&version={version}&clearance=team",
    )
    _assert(status == 404, "cite missing artifact must be 404")
    status, retire_owned = _call(
        "POST", "/api/context/retire",
        body={"scope": SCOPE, "base": None, "idem_key": "retire-owned-1",
              "unit_key": "issue:88", "clearance": "team"},
    )
    _assert(status == 403, "retire of kind-owned unit must be denied")
    status, staged_upload = _call(
        "POST", "/api/context/upload",
        body={"scope": SCOPE, "unit_key": "doc:staged", "title": "staged",
              "content": "staged content", "visibility": "team",
              "idem_key": "upload-staged-1", "clearance": "team"},
    )
    _assert(status == 200 and staged_upload.get("outcome") == "ok", "upload doc:staged failed")
    status, retired = _call(
        "POST", "/api/context/retire",
        body={"scope": SCOPE, "base": staged_upload["version"], "idem_key": "retire-1",
              "unit_key": "doc:staged", "clearance": "team"},
    )
    _assert(status == 200 and retired.get("outcome") == "ok", "retire failed")
    status, retired_read = _call(
        "GET",
        f"/api/context/read?scope={SCOPE}&unit_key=doc:staged&view=source&version={retired['version']}&clearance=team",
    )
    _assert(status == 404, "retired unit must be 404")

    status, ceiling = _call("POST", "/api/context/ceiling", body={"scope": SCOPE, "ceiling": "team", "clearance": "team"})
    _assert(status == 200 and ceiling.get("ceiling") == "team", "ceiling set failed")
    status, org_upload = _call(
        "POST", "/api/context/upload",
        body={"scope": SCOPE, "unit_key": "doc:org", "title": "o", "content": "o",
              "visibility": "org", "idem_key": "org-1", "clearance": "team"},
    )
    _assert(status == 400, "upload above ceiling must fail")
    status, _ = _call("POST", "/api/context/ceiling", body={"scope": SCOPE, "ceiling": "org", "clearance": "team"})
    _assert(status == 200, "ceiling restore failed")
    status, ceiling_denied = _call(
        "POST", "/api/context/ceiling", body={"scope": SCOPE, "ceiling": "org", "clearance": "team"},
        token=TOKEN_U3,
    )
    _assert(status == 403, "non-reviewer ceiling mutation must be denied")
    status, audit_denied = _call(
        "GET", f"/api/context/audit?scope={SCOPE}&limit=10&clearance=team", token=TOKEN_U3,
    )
    _assert(status == 200 and not audit_denied.get("items"), "non-reviewer audit lookup must be empty")
    status, access_denied = _call(
        "GET", f"/api/context/access?scope={SCOPE}&limit=10&clearance=team", token=TOKEN_U3,
    )
    _assert(status == 200 and not access_denied.get("items"), "non-reviewer access lookup must be empty")

    status, bad_scope = _call(
        "POST", "/api/context/resolve", body={"scope": "team:not-a-scope", "clearance": "team"},
    )
    _assert(status == 400 and bad_scope.get("detail", {}).get("error_code") == "INVALID_SCOPE",
            "invalid scope shape must be 400")
    status, org_upload = _call(
        "POST", "/api/context/upload",
        body={"scope": ORG_SCOPE, "unit_key": "doc:org-handbook", "title": "org handbook",
              "content": "org handbook", "visibility": "team", "idem_key": "org-scope-upload-1",
              "clearance": "team"},
    )
    _assert(status == 200 and org_upload.get("outcome") == "ok", "org scope upload failed")
    status, org_state = _call(
        "POST", "/api/context/resolve", body={"scope": ORG_SCOPE, "clearance": "team"},
    )
    _assert(status == 200 and org_state.get("current_version") == org_upload["version"],
            "org scope resolve failed")
    org_version = org_state["current_version"]
    status, member_read = _call(
        "GET",
        f"/api/context/read?scope={ORG_SCOPE}&unit_key=doc:org-handbook&view=source"
        f"&version={org_version}&clearance=team",
        token=TOKEN_U2,
    )
    _assert(status == 200 and member_read.get("content") == "org handbook",
            "org member read must be 200")
    status, outsider_read = _call(
        "GET",
        f"/api/context/read?scope={ORG_SCOPE}&unit_key=doc:org-handbook&view=source"
        f"&version={org_version}&clearance=team",
        token=TOKEN_U3,
    )
    _assert(status == 404, "non-member org read must be 404")
    status, member_upload = _call(
        "POST", "/api/context/upload", token=TOKEN_U2,
        body={"scope": ORG_SCOPE, "unit_key": "doc:member", "title": "member",
              "content": "member", "visibility": "team", "idem_key": "org-scope-upload-2",
              "clearance": "team"},
    )
    _assert(status == 403, "org member upload must be 403")

    status, scopes_u1 = _call("GET", "/api/context/scopes?limit=1")
    _assert(status == 200 and len(scopes_u1.get("items", [])) == 1 and scopes_u1.get("has_more"),
            "scope discovery first page failed")
    status, scopes_u3 = _call("GET", "/api/context/scopes?limit=10", token=TOKEN_U3)
    _assert(status == 200 and not scopes_u3.get("items"), "outsider scope discovery must be empty")
    status, scopes_page2 = _call(
        "GET", f"/api/context/scopes?limit=1&cursor={scopes_u1['next_cursor']}")
    _assert(status == 200 and scopes_page2.get("items")
            and scopes_page2["items"][0]["scope"] != scopes_u1["items"][0]["scope"],
            "scope discovery second page failed")

    result["checks"] = "ok"
    return result


def main() -> int:
    env = _compose_env()
    tmp_configs = env.pop("_CONTEXT_E2E_TMP_CONFIGS", "")
    try:
        _compose(env, "up", "-d", "mysql")
        _wait_mysql(env)
        _reset_database(env)
        _compose(env, "up", "-d", "mocks", "mgmt", "event")
        _wait_http(f"http://127.0.0.1:{MGMT_PORT}/health")
        _wait_http(f"http://127.0.0.1:{EVENT_PORT}/health")
        _seed(env, env["CONTEXT_E2E_CONFIGS_DIR"])
        result = _run_checks()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        if os.environ.get("CONTEXT_E2E_KEEP") != "1":
            _compose(env, "down", "-t", "1", check=False)
        if tmp_configs and os.environ.get("CONTEXT_E2E_KEEP") != "1":
            shutil.rmtree(Path(tmp_configs).parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
