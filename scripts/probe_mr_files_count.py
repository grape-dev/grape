"""校验 /pulls/{n}/files 是否真有数据（避免重叠结论是假的零）。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=60))


prs = get(f"{BASE}/pulls?state=open&base=weekly-10&per_page=50")
for p in prs:
    n = p["number"]
    files = get(f"{BASE}/pulls/{n}/files?per_page=100")
    cnt = len(files) if isinstance(files, list) else -1
    print(f"MR {n}: files={cnt}  {(p.get('title') or '')[:50]}")