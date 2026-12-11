"""打印指定 MR 的文件清单，校验 /files 字段形态。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
N = int(os.environ.get("MR", "1133"))


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=60))


files = get(f"{BASE}/pulls/{N}/files?per_page=100")
print("type:", type(files).__name__, "len:", len(files) if isinstance(files, list) else "-")
if isinstance(files, list):
    print("first entry keys:", sorted(files[0].keys()) if files else "-")
    for f in files:
        print(" ", f.get("new_path") or f.get("filename") or f.get("old_path"))