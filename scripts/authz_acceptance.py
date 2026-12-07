"""authz 端到端验收脚本（stdlib；M4 在 ECS 上直接跑）。

覆盖 18 端点里的主路径与拒绝路径，自建数据、不依赖既有绑定：
  ① health ② 主体登记 ③ 建包+授权 ④ check allow ⑤ check deny
  ⑥ deny 规则优先 ⑦ 撤销规则恢复 ⑧ 默认档 ⑨ effective ⑩ decisions
  ⑪ 在用包不可删 ⑫ 撤权即时生效 ⑬ 批量判定 ⑭ 契约版本 503

用法：
  python scripts/authz_acceptance.py [--base-url http://127.0.0.1:38085]
  环境：GRAPE_AUTHZ_TOKEN（strict 服务必填）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:38085"
TOKEN = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
VERSION: str | None = None
FAILED: list[str] = []
ORG = "org:acc"
REPO = "org:acc/repo:R"


def req(method: str, path: str, body: dict | None = None,
        *, send_version: bool = True, send_token: bool = True) -> tuple[int, dict | str]:
    headers = {"Content-Type": "application/json"}
    if send_token and TOKEN:
        headers["X-Authz-Token"] = TOKEN
    if send_version and VERSION:
        headers["X-Contract-Version"] = VERSION
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "ignore")
        try:
            return exc.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return exc.code, raw[:300]


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS" if ok else "FAIL") + f"  {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILED.append(name)


def main() -> int:
    global BASE, VERSION
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("GRAPE_AUTHZ_BASE_URL", BASE))
    args = parser.parse_args()
    BASE = args.base_url.rstrip("/")

    status, body = req("GET", "/health", send_version=False)
    check("① health", status == 200 and isinstance(body, dict) and body.get("ok") is True, f"status={status}")
    if isinstance(body, dict):
        VERSION = body.get("contract_version")
        check("   schema_version", bool(body.get("schema_version")))

    if TOKEN:
        status, _ = req("GET", "/v1/subjects", send_token=False)
        check("   strict：无令牌 401", status == 401, f"status={status}")

    status, _ = req("POST", "/v1/subjects/upsert", {"external_ref": "grape:acc", "kind": "human"})
    check("② 主体登记", status == 200, f"status={status}")

    status, _ = req("PUT", "/v1/roles/acc-member", {
        "code": "acc-member", "selector": {"actions": ["org.member.read"]},
    })
    check("③ 建组织包", status == 200, f"status={status}")
    status, _ = req("POST", "/v1/bindings", {
        "op": "grant", "subject": "grape:acc", "bundle": "acc-member", "scope": ORG,
    })
    check("   授组织包", status == 200, f"status={status}")
    status, _ = req("POST", "/v1/bindings", {
        "op": "grant", "subject": "grape:acc", "bundle": "repo-writer", "scope": REPO,
    })
    check("   授仓库包", status == 200, f"status={status}")

    def decide(cap: str, tier: str = "write") -> dict:
        _, res = req("POST", "/v1/check", {
            "subject": "grape:acc", "capability": cap, "scope": REPO,
            "credential": {"kind": "jwt", "tier": tier},
        })
        return res if isinstance(res, dict) else {}

    res = decide("repo.code.read")
    check("④ check allow", res.get("allow") is True, f"reason={res.get('reason')}")
    res = decide("repo.code.delete")
    check("⑤ check deny（越级）", res.get("allow") is False, f"reason={res.get('reason')}")

    _, added = req("POST", "/v1/deny-rules", {
        "op": "add", "scope_ref": REPO, "capability": "repo.code.read",
    })
    check("⑥ deny 规则登记", added.get("id") is True or bool(added.get("id")), str(added)[:60])
    res = decide("repo.code.read")
    check("   deny 优先", res.get("allow") is False and res.get("reason") == "EXPLICIT_DENY",
          f"reason={res.get('reason')}")
    deny_id = added.get("id") if isinstance(added, dict) else None
    if deny_id:
        req("POST", "/v1/deny-rules", {"op": "remove", "id": deny_id})
    res = decide("repo.code.read")
    check("⑦ 撤销 deny 恢复", res.get("allow") is True, f"reason={res.get('reason')}")

    status, _ = req("PUT", "/v1/org-default", {"org_id": "acc", "mode": "none"})
    mode = req("GET", "/v1/org-default?org_id=acc")[1]
    check("⑧ 默认档 none", status == 200 and isinstance(mode, dict) and mode.get("mode") == "none")

    status, eff = req("GET", f"/v1/effective?subject=grape:acc&capability=repo.code.read&scope={REPO}")
    check("⑨ effective", status == 200 and isinstance(eff, dict) and eff.get("allow") is True,
          str(eff)[:80])

    status, decisions = req("GET", f"/v1/decisions?scope={REPO}")
    items = decisions.get("items") if isinstance(decisions, dict) else []
    check("⑩ decisions", status == 200 and bool(items), f"items={len(items or [])}")

    status, body = req("DELETE", "/v1/roles/repo-writer")
    code = body.get("error_code") if isinstance(body, dict) else ""
    check("⑪ 系统包不可删", status == 400 and code == "BUNDLE_SYSTEM_READONLY", f"{status}/{code}")

    req("POST", "/v1/bindings", {
        "op": "revoke", "subject": "grape:acc", "bundle": "repo-writer", "scope": REPO,
    })
    res = decide("repo.code.read")
    check("⑫ 撤权即时生效", res.get("allow") is False, f"reason={res.get('reason')}")

    status, batch = req("POST", "/v1/check_batch", {"items": [
        {"subject": "grape:acc", "capability": "repo.code.read", "scope": REPO},
        {"subject": "grape:acc", "capability": "repo.code.push", "scope": REPO},
    ]})
    results = batch.get("results") if isinstance(batch, dict) else []
    check("⑬ 批量判定", status == 200 and len(results or []) == 2, f"n={len(results or [])}")

    status, _ = req("POST", "/v1/check", {
        "subject": "grape:acc", "capability": "repo.code.read", "scope": REPO,
    }, send_version=False)
    # 不带版本头在非 strict 下允许；strict 下由服务端拦。成功/失败都不算错，仅记录。
    print(f"INFO  无版本头 -> status={status}")

    bad = urllib.request.Request(BASE + "/v1/check",
                                 data=json.dumps({"subject": "x", "capability": "repo.code.read",
                                                  "scope": REPO}).encode(),
                                 headers={"Content-Type": "application/json",
                                          "X-Contract-Version": "0.0.0",
                                          **({"X-Authz-Token": TOKEN} if TOKEN else {})},
                                 method="POST")
    try:
        urllib.request.urlopen(bad, timeout=5)
        version_status = 200
    except urllib.error.HTTPError as exc:
        version_status = exc.code
    check("⑭ 契约版本不认识 503", version_status == 503, f"status={version_status}")

    print("-" * 50)
    if FAILED:
        print(f"FAILED: {len(FAILED)} -> {FAILED}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())