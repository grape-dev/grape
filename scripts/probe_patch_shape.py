"""查看 /pulls/{n}/files 的 patch 字段形态。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
N = os.environ.get("MR", "1133")


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


files = get(f"{BASE}/pulls/{N}/files?per_page=100")
f = files[0]
print("keys:", sorted(f.keys()))
p = f.get("patch")
print("patch type:", type(p).__name__)
if isinstance(p, dict):
    print("patch keys:", sorted(p.keys()))
    for k, v in p.items():
        print(f"  {k}: {type(v).__name__} len={len(v) if hasattr(v,'__len__') else '-'}")
        print("   head:", str(v)[:220])
else:
    print(str(p)[:300])