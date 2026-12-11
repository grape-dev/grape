"""估算 MR 1133 / 1102 在本批合入后 rebase 时的冲突面（只读）。

原理：两者 base 与我们的 base 同为旧 weekly-10（8a80db968），行号坐标系一致。
- 我们的改动行区间：git diff -U0 gitcode/weekly-10..HEAD -- <file> 的 hunk 头
- 他们的改动行区间：API /pulls/{n}/files 的 patch 字段 hunk 头（相对 target 文件）
- 区间相交 = 大概率真冲突；不相交 = 自动合并
"""
import json
import os
import re
import subprocess
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
TARGET = "gitcode/weekly-10"
MRS = [int(x) for x in os.environ.get("MRS", "1133,1102").split(",")]

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


def parse_ranges(text):
    """返回 target 侧改动行区间（+side）列表。"""
    out = []
    for line in text.splitlines():
        m = HUNK.match(line)
        if m:
            start = int(m.group(3))
            count = int(m.group(4) or 1)
            if count == 0:
                start, count = start, 1
            out.append((start, start + count - 1))
    return out


def our_diff_files():
    out = subprocess.run(["git", "diff", "--name-only", f"{TARGET}..HEAD"],
                         capture_output=True, text=True).stdout.split()
    return set(out)


def our_ranges(path):
    r = subprocess.run(["git", "diff", "-U0", f"{TARGET}..HEAD", "--", path],
                       capture_output=True, text=True).stdout
    return parse_ranges(r)


def overlap(a, b):
    hits = []
    for s1, e1 in a:
        for s2, e2 in b:
            lo, hi = max(s1, s2), min(e1, e2)
            if lo <= hi:
                hits.append((lo, hi))
    return hits


def main():
    our = our_diff_files()
    for n in MRS:
        info = get(f"{BASE}/pulls/{n}")
        head = info.get("head") or {}
        print(f"\n===== MR {n} | {info.get('title','')[:70]}")
        print(f"  source={head.get('ref')} sha={(head.get('sha') or '')[:8]} "
              f"base={(info.get('base') or {}).get('ref')}")
        files = get(f"{BASE}/pulls/{n}/files?per_page=100")
        rows = []
        for f in files:
            name = f.get("filename")
            if name not in our:
                continue
            patch = f.get("patch")
            if isinstance(patch, dict):
                patch = patch.get("diff") or ""
            theirs = parse_ranges(patch or "")
            mine = our_ranges(name)
            hits = overlap(mine, theirs)
            rows.append((name, len(mine), len(theirs), hits))
        rows.sort(key=lambda r: -len(r[3]))
        for name, nm, nt, hits in rows:
            verdict = "冲突概率高" if hits else "应可自动合并"
            print(f"  - {name}: 我方 {nm} 段 / 对方 {nt} 段 / 相交 {len(hits)} 段 → {verdict}")
            if hits:
                print(f"      相交区间: {hits[:6]}")
        print(f"  总计重叠文件 {len(rows)} 个，其中相交 {sum(1 for r in rows if r[3])} 个")


if __name__ == "__main__":
    main()