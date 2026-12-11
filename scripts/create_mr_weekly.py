"""建 MR：weekly-mys -> weekly-10（单 MR，ff）。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
BODY = open("/root/.hermes/state/mr-body-weekly-mys-to-weekly-10.md", encoding="utf-8").read()
TITLE = "release: weekly-mys batch into weekly-10 (5 features, 35 commits, linear)"


def call(url, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "PRIVATE-TOKEN": TOK, "Content-Type": "application/json"},
        method=method or ("POST" if data else "GET"))
    return json.load(urllib.request.urlopen(req, timeout=120))


pr = call(f"{BASE}/pulls", {
    "head": "weekly-mys",
    "base": "weekly-10",
    "title": TITLE,
    "body": BODY,
})
print("created:", pr.get("number"), pr.get("html_url") or pr.get("web_url"))

n = pr.get("number")
detail = call(f"{BASE}/pulls/{n}")
for k in ("number", "state", "title", "mergeable_state", "commits_count",
          "changed_files", "additions", "deletions"):
    print(f"{k}: {detail.get(k)}")
ms = detail.get("mergeable_state") or {}
print("mergeable_state:", json.dumps(ms, ensure_ascii=False))
print("head sha:", (detail.get("head") or {}).get("sha") if isinstance(detail.get("head"), dict) else detail.get("head"))