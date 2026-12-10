"""auth 能力演示 / 验收脚本（对 mgmt BFF，不直连库）。

演示链：能力目录 → 建自定义角色 → 授权 → effective 允许 → 撤销 → effective 拒绝
→ 清理角色；可选演示 API Key 绑定能力项。

用法（密码走环境变量，不落盘）：
  GRAPE_DEMO_USER=changhui GRAPE_DEMO_PASSWORD=*** \
  GRAPE_DEMO_ORG=<org_id> GRAPE_DEMO_REPO=grape-auth \
  python scripts/authz_demo.py

退出码 0=全部通过；1=有失败。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


class DemoError(RuntimeError):
    pass


def _call(base: str, path: str, payload=None, token: str | None = None, method: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:300]
        raise DemoError(f"{path} -> HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise DemoError(f"{path} -> 连接失败: {exc}") from exc


def _check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("GRAPE_BASE_URL", "http://127.0.0.1:38080"))
    ap.add_argument("--username", default=os.environ.get("GRAPE_DEMO_USER", ""))
    ap.add_argument("--password", default=os.environ.get("GRAPE_DEMO_PASSWORD", ""))
    ap.add_argument("--org-id", default=os.environ.get("GRAPE_DEMO_ORG", ""))
    ap.add_argument("--repo", default=os.environ.get("GRAPE_DEMO_REPO", ""))
    ap.add_argument("--subject", default=os.environ.get("GRAPE_DEMO_SUBJECT", ""),
                    help="默认用登录人 grape:<uid>")
    ap.add_argument("--capability", default="repo.issue.update")
    ap.add_argument("--api-key-demo", action="store_true")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")
    if not (args.username and args.password and args.org_id and args.repo):
        print("缺少参数：--username/--password/--org-id/--repo（或对应环境变量）")
        return 2

    role = f"demo-{int(time.time())}"
    scope = f"org:{args.org_id}/repo:{args.repo}"
    ok = True
    authed = False
    try:
        login = _call(base, "/api/auth/login", {"username": args.username, "password": args.password})
        token = login.get("token") or ""
        uid = str((login.get("user") or {}).get("id") or "")
        subject = args.subject or f"grape:demo-{role}"
        if not token:
            raise DemoError("登录成功但拿不到 token")
        authed = True

        _call(base, "/api/authz/subjects/upsert", {
            "external_ref": subject, "kind": "human", "op": "upsert",
        }, token=token)
        _call(base, "/api/authz/bindings", {
            "op": "grant", "subject": subject, "bundle": "org-member",
            "scope": f"org:{args.org_id}", "org_id": args.org_id,
        }, token=token)

        caps = _call(base, "/api/authz/capabilities", token=token).get("items", [])
        ok &= _check("能力目录", len(caps) >= 1, f"{len(caps)} 条")
        target = next((c for c in caps if c.get("code") == args.capability), None)
        ok &= _check("能力码存在", target is not None, args.capability)

        _call(base, f"/api/authz/roles/{role}", {
            "code": role, "org_id": args.org_id, "selector": None,
            "capabilities": [args.capability],
        }, token=token, method="PUT")
        ok &= _check("创建自定义角色", True, role)

        _call(base, "/api/authz/bindings", {
            "op": "grant", "subject": subject, "bundle": role,
            "scope": scope, "org_id": args.org_id,
        }, token=token)
        ok &= _check("授权", True, f"{subject} @ {scope}")

        eff = _call(base, f"/api/authz/effective?subject={urllib.parse.quote(subject)}"
                          f"&capability={urllib.parse.quote(args.capability)}"
                          f"&scope={urllib.parse.quote(scope)}", token=token)
        ok &= _check("effective 允许", bool(eff.get("allow")),
                     f"reason={eff.get('reason')} reason_zh={eff.get('reason_zh')}")

        _call(base, "/api/authz/bindings", {
            "op": "revoke", "subject": subject, "bundle": role,
            "scope": scope, "org_id": args.org_id,
        }, token=token)
        eff2 = _call(base, f"/api/authz/effective?subject={urllib.parse.quote(subject)}"
                           f"&capability={urllib.parse.quote(args.capability)}"
                           f"&scope={urllib.parse.quote(scope)}", token=token)
        ok &= _check("撤销后拒绝", not bool(eff2.get("allow")),
                     f"reason={eff2.get('reason')} reason_zh={eff2.get('reason_zh')}")

        if args.api_key_demo:
            tokens = _call(base, "/api/authz/api-tokens", token=token).get("items", [])
            if not tokens:
                print("[SKIP] 当前用户没有 API Key，跳过 API Key 演示")
            else:
                tid = str(tokens[0].get("id"))
                key_ref = f"key:{tid}"
                _call(base, f"/api/authz/api-keys/{tid}/grants", {
                    "org_id": args.org_id, "scope": scope, "capabilities": [args.capability],
                }, token=token, method="PUT")
                keff = _call(base, f"/api/authz/effective?subject={urllib.parse.quote(key_ref)}"
                                  f"&capability={urllib.parse.quote(args.capability)}"
                                  f"&scope={urllib.parse.quote(scope)}&credential_kind=key", token=token)
                ok &= _check("API Key 能力项生效", bool(keff.get("allow")),
                             f"key={tid} reason={keff.get('reason')}")
                _call(base, f"/api/authz/api-keys/{tid}/grants", {
                    "org_id": args.org_id, "scope": scope, "capabilities": [],
                }, token=token, method="PUT")
                print("[CLEAN] API Key 演示授权已撤销")

    except DemoError as exc:
        ok = False
        print(f"[FAIL] 演示中断：{exc}")
    finally:
        if authed:
            try:
                _call(base, "/api/authz/bindings", {
                    "op": "revoke", "subject": subject,
                    "bundle": role, "scope": scope, "org_id": args.org_id,
                }, token=token)
                _call(base, "/api/authz/bindings", {
                    "op": "revoke", "subject": subject,
                    "bundle": "org-member", "scope": f"org:{args.org_id}",
                    "org_id": args.org_id,
                }, token=token)
            except Exception:  # noqa: BLE001
                pass
            try:
                req = urllib.request.Request(
                    f"{base}/api/authz/roles/{role}?org_id={args.org_id}",
                    headers={"Authorization": "Bearer " + token}, method="DELETE")
                urllib.request.urlopen(req, timeout=15).read()
                print("[CLEAN] 演示角色已删除")
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] 角色清理失败（可手工删）：{exc}")

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())