"""拉取 MR 评论（/comments 与 /notes 两个端点都试），落盘原文供分析。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
N = os.environ.get("MR", "1153")


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


out = {}
for ep in ("comments", "notes"):
    try:
        data = get(f"{BASE}/pulls/{N}/{ep}?per_page=100")
        out[ep] = data
        print(f"== {ep}: {len(data) if isinstance(data, list) else 'obj'} ==")
    except Exception as e:                                     # noqa: BLE001
        print(f"== {ep} failed: {str(e)[:80]} ==")

path = f"/root/.hermes/state/mr{N}_comments.json"
with open(path, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("saved:", path)

for ep, data in out.items():
    if not isinstance(data, list):
        continue
    for i, c in enumerate(data):
        author = (c.get("user") or {}).get("login") or c.get("author") or c.get("username") or "?"
        body = (c.get("body") or c.get("note") or "")
        print(f"\n--- [{ep}#{i}] {author} len={len(body)}")
        print(body[:700])