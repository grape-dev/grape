"""拉真实 issue 评论，看 GitCode「回复」产生的引用形态（验证能否可靠识别引用块）。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
OWNER = os.environ.get("OWNER", "huawei-developers")
REPO = os.environ.get("REPO", "aishell-dsh-plugins")
NUM = os.environ.get("NUM", "1")


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


for base in (f"https://api.gitcode.com/api/v5/repos/{OWNER}/{REPO}",
             f"https://api.gitcode.com/api/v5/repos/{OWNER}/{REPO}"):
    try:
        notes = get(f"{base}/issues/{NUM}/comments?per_page=100")
        break
    except Exception as e:                                     # noqa: BLE001
        print("fetch failed:", str(e)[:80])
        notes = []
print("comments:", len(notes) if isinstance(notes, list) else notes)

for n in (notes if isinstance(notes, list) else []):
    body = n.get("body") or n.get("note") or ""
    quote_lines = [l for l in body.splitlines() if l.lstrip().startswith(">")]
    head = [l for l in body.splitlines() if l.strip()][:2]
    author = (n.get("user") or {}).get("login") or n.get("author") or "?"
    print(f"\n--- id={n.get('id')} author={author} len={len(body)} 引用行={len(quote_lines)}")
    for l in head:
        print("   head |", l[:110])
    if quote_lines:
        # 找引用块结束后的第一段（用户自己的话）
        lines = body.splitlines()
        idx = max(i for i, l in enumerate(lines) if l.lstrip().startswith(">"))
        tail = [l for l in lines[idx + 1:] if l.strip()][:2]
        for l in tail:
            print("   tail |", l[:110])