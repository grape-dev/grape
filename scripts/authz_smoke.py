"""authz 第 5 进程冒烟（只用 stdlib；可在 ECS 上直接跑）。

用法：
  python scripts/authz_smoke.py [--base-url http://127.0.0.1:38085]
  环境：GRAPE_AUTHZ_TOKEN（若服务开 strict 则必填）

退出码：0 全绿；1 有失败。失败即视为部署未通过。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

FAILED: list[str] = []


def _call(base: str, method: str, path: str, body: dict | None = None,
          version: str | None = None) -> tuple[int, dict | str]:
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    if token:
        headers["X-Authz-Token"] = token
    if version:
        headers["X-Contract-Version"] = version
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("GRAPE_AUTHZ_BASE_URL", "http://127.0.0.1:38085"))
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    status, body = _call(base, "GET", "/health")
    check("health 200", status == 200, f"status={status}")
    if isinstance(body, dict):
        check("health ok", body.get("ok") is True)
        check("库表 >=10", int(body.get("tables") or 0) >= 10, f"tables={body.get('tables')}")
        check("schema_version 非空", bool(body.get("schema_version")))
        version = body.get("contract_version")
    else:
        version = None

    status, body = _call(base, "GET", "/v1/capabilities", version=version)
    check("capabilities 200", status == 200, f"status={status}")
    if isinstance(body, dict):
        check("能力目录非空", bool(body.get("items")))

    status, body = _call(base, "POST", "/v1/check", {
        "subject": "grape:smoke-not-registered",
        "capability": "repo.code.read",
        "scope": "org:smoke/repo:smoke",
        "credential": {"kind": "jwt", "tier": "write"},
    }, version=version)
    check("check 返回判定而非 5xx", status == 200, f"status={status}")
    if isinstance(body, dict):
        check("未登记主体被拒", body.get("allow") is False)
        check("拒因可读", bool(body.get("reason")))

    status, body = _call(base, "POST", "/v1/check",
                        {"subject": "x", "capability": "repo.code.read", "scope": "org:a/repo:b"},
                        version="0.0.0")
    check("版本不认识即 503", status == 503, f"status={status}")

    print("-" * 48)
    if FAILED:
        print(f"FAILED: {len(FAILED)} -> {FAILED}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())