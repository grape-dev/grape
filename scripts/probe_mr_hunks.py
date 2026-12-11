"""打印指定 MR 在某文件的关键 hunk 原文，便于写冲突处置口径。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
MR = int(os.environ.get("MR", "1133"))
ONLY = os.environ.get("FILE", "")
CONTEXT = int(os.environ.get("CTX", "40"))


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


files = get(f"{BASE}/pulls/{MR}/files?per_page=100")
for f in files:
    name = f.get("filename")
    if ONLY and ONLY not in name:
        continue
    p = f.get("patch")
    diff = p.get("diff") if isinstance(p, dict) else p
    if not diff:
        continue
    print(f"\n===== {name} =====")
    print(diff[:6000])