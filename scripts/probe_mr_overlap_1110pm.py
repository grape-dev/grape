"""列出 base=weekly-10 的 open MR 与本批 43 文件的重叠面（只读）。"""
import json
import os
import subprocess
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=60))


def main():
    our = set(subprocess.run(
        ["git", "diff", "--name-only", "gitcode/weekly-10..HEAD"],
        capture_output=True, text=True).stdout.split())
    print("our files:", len(our))
    prs = get(f"{BASE}/pulls?state=open&base=weekly-10&per_page=50")
    hits = []
    for p in prs:
        n = p["number"]
        try:
            files = get(f"{BASE}/pulls/{n}/files?per_page=100")
        except Exception as e:                                  # noqa: BLE001
            print(n, "files err", str(e)[:60])
            continue
        fs = {f.get("filename") or f.get("new_path") or f.get("old_path")
              for f in (files if isinstance(files, list) else [])}
        inter = sorted(our.intersection(fs))
        if inter:
            hits.append((n, p.get("title", ""), inter))
    hits.sort(key=lambda x: -len(x[2]))
    for n, title, inter in hits:
        print(f"\nMR {n} overlap {len(inter)}: {title[:70]}")
        for f in inter[:10]:
            print("    -", f)
    print("\n总重叠 MR 数:", len(hits), "/ open:", len(prs))


if __name__ == "__main__":
    main()