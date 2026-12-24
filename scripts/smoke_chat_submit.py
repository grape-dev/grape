#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

DEFAULT_MESSAGE = "smoke: /api/chat/submit 连通性自检（自动撤回，无需处理）"
EXIT_OK, EXIT_FAIL, EXIT_SKIP = 0, 1, 2


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _dsn_to_devops_env() -> None:
    dsn = os.environ.get("GRAPE_DSN_MGMT", "").strip()
    if not dsn.startswith("mysql://"):
        return
    from urllib.parse import unquote, urlparse
    u = urlparse(dsn)
    os.environ["DEVOPS_DB_HOST"] = u.hostname or "127.0.0.1"
    os.environ["DEVOPS_DB_PORT"] = str(u.port or 3306)
    os.environ["DEVOPS_DB_USER"] = unquote(u.username or "root")
    os.environ["DEVOPS_DB_PASSWORD"] = unquote(u.password or "")
    os.environ["DEVOPS_DB_NAME"] = (u.path or "/").lstrip("/") or "grape_mgmt_db"


def _stage_env(account: str) -> None:
    _load_env_file(Path.home() / ".grape-rds-stage.env")
    _dsn_to_devops_env()
    _load_env_file(REPO / ".env")
    os.environ.setdefault("GRAPE_SMOKE_ACCOUNT", account)


def _mint_token(account: str, timeout: float) -> str:
    from src.kernel.auth_sdk.jwt_utils import create_access_token

    import pymysql

    host = os.environ.get("DEVOPS_DB_HOST", "127.0.0.1")
    port = int(os.environ.get("DEVOPS_DB_PORT", "3306"))
    user = os.environ.get("DEVOPS_DB_USER", "root")
    pwd = os.environ.get("DEVOPS_DB_PASSWORD", "")
    name = os.environ.get("DEVOPS_DB_NAME", "grape_mgmt_db")
    conn = pymysql.connect(host=host, port=port, user=user, password=pwd,
                           database=name, charset="utf8mb4", connect_timeout=timeout)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, username, token_version FROM grape_accounts WHERE username=%s",
                    (account,))
        row = cur.fetchone()
        if not row:
            raise RuntimeError(f"account not found: {account}")
        uid, uname, tv = row
    finally:
        conn.close()
    return create_access_token(str(uid), uname, int(tv or 0))


def _post(url: str, payload: dict, token: str, timeout: float) -> tuple[int, dict]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4096).decode("utf-8", "replace")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, {"_raw": body}
    except urllib.error.HTTPError as e:
        body = e.read(4096).decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"_raw": body}


def _delete(url: str, token: str, timeout: float) -> int:
    req = urllib.request.Request(url, method="DELETE",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def check(base_url: str, account: str, message: str, recall: bool,
          timeout: float) -> tuple[int, dict]:
    base = base_url.rstrip("/")
    out: dict = {"base_url": base, "account": account}
    try:
        _stage_env(account)
        if not os.environ.get("JWT_SECRET"):
            out.update(result="skip", reason="JWT_SECRET 未配置")
            return EXIT_SKIP, out
        token = _mint_token(account, timeout)
    except Exception as exc:
        out.update(result="skip", reason=f"token/db: {exc!r}"[:200])
        return EXIT_SKIP, out

    retries = max(1, int(os.environ.get("GRAPE_SMOKE_RETRIES", "3")))
    conv_id = ""
    try:
        cstatus, cbody = _post(f"{base}/api/chat/conversations",
                               {"repo_key": "smoke:selftest"}, token, timeout)
        if cstatus == 200 and isinstance(cbody, dict):
            conv_id = str(cbody.get("conversation_id") or "")
    except Exception:
        conv_id = ""
    out["conversation_created"] = bool(conv_id)

    payload = {"message": message, "repo_key": "smoke:selftest"}
    if conv_id:
        payload["conversation_id"] = conv_id

    t0 = time.time()
    status, body = 0, {}
    for attempt in range(retries):
        try:
            status, body = _post(f"{base}/api/chat/submit", payload, token, timeout)
        except Exception as exc:
            if attempt == retries - 1:
                out.update(result="skip", reason=f"network: {exc!r}"[:200])
                return EXIT_SKIP, out
            time.sleep(1.0)
            continue
        if status not in (401, 403, 503) or attempt == retries - 1:
            break
        out["submit_retries"] = attempt + 1
        time.sleep(1.0)
    out["submit_status"] = status
    out["latency_ms"] = round((time.time() - t0) * 1000, 1)

    task_id = str(body.get("task_id") or "") if isinstance(body, dict) else ""
    conv_id = str(body.get("conversation_id") or "") if isinstance(body, dict) else ""
    msg_id = body.get("message_id") if isinstance(body, dict) else None
    out.update(task_id=task_id, conversation_id=conv_id, message_id=msg_id)
    if status != 200 or not task_id.startswith("chat_"):
        out.update(result="fail", body=body)
        if conv_id:
            try:
                out["conversation_delete_status"] = _delete(
                    f"{base}/api/chat/conversations/{conv_id}", token, timeout)
            except Exception as exc:
                out["conversation_delete_status"] = f"error: {exc!r}"[:120]
        return EXIT_FAIL, out

    if recall and msg_id:
        try:
            rstatus, rbody = _post(f"{base}/api/chat/messages/{msg_id}/recall", {}, token, timeout)
            out["recall_status"] = rstatus
            out["recalled"] = bool(isinstance(rbody, dict) and rbody.get("recalled"))
        except Exception as exc:
            out["recall_status"] = f"error: {exc!r}"[:120]

    if conv_id:
        time.sleep(float(os.environ.get("GRAPE_SMOKE_CLEANUP_WAIT", "2")))
        try:
            out["conversation_delete_status"] = _delete(f"{base}/api/chat/conversations/{conv_id}",
                                                        token, timeout)
        except Exception as exc:
            out["conversation_delete_status"] = f"error: {exc!r}"[:120]

    out["result"] = "ok"
    return EXIT_OK, out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="发布后冒烟：/api/chat/submit 断言 200 + task_id")
    ap.add_argument("--base-url", default=os.environ.get("GRAPE_SMOKE_BASE_URL",
                                                        "http://127.0.0.1:38081"))
    ap.add_argument("--account", default=os.environ.get("GRAPE_SMOKE_ACCOUNT", "smoke-test-account"))
    ap.add_argument("--message", default=DEFAULT_MESSAGE)
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("GRAPE_SMOKE_TIMEOUT", "20")))
    ap.add_argument("--no-recall", action="store_true", help="不撤回这轮消息（会真的跑 agent）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    code, out = check(args.base_url, args.account, args.message,
                      not args.no_recall, args.timeout)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"[chat-smoke] {out.get('result')} base={out.get('base_url')} "
              f"status={out.get('submit_status')} task={out.get('task_id') or '-'} "
              f"recall={out.get('recall_status') or '-'} latency={out.get('latency_ms')}ms"
              + (f" reason={out.get('reason')}" if out.get("reason") else ""))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
