"""只读：本批（ea76c5911..HEAD）到 arch-weekly-11 的移植可行性映射表。

输出：每个改动文件 → arch 线落点 / 是否存在 / 两侧体量 / 本批标记是否已在目标线。
不修改任何文件，不动工作区。
跑法：cd /root/grape-oss && PYTHONPATH=. .venv/bin/python scripts/port_preflight_20261111.py
"""
from __future__ import annotations

import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = "ea76c5911"
DST = "gitcode/arch-weekly-11"

# 每个 issue 组的关键标记（用于判断目标线是否已有等价内容）
MARKERS = {
    "#1942": ("force_resend_hint", "payload.force"),
    "#1948": ("exclude_seq", "queued", "_enqueue_a2a_queued"),
    "#1962": ("normalize_event_time", "exclude_event_seq"),
    "#1963": ("classify_qa_conclusion", "_QA_PARTIAL_NEG_FAIL_RE"),
    "#1961": ("_tasksBusyText", "tasks.searching"),
    "#1954": ("resolve_delivery_sha", "align_worktree_to_delivery"),
    "ver": ("__I18N_CACHE_VER__",),
}


def git(*args, text=True):
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=text)


def exists(rev, path):
    return git("cat-file", "-e", f"{rev}:{path}").returncode == 0


def basename_candidates(path):
    base = os.path.basename(path)
    out = git("ls-tree", "-r", "--name-only", DST).stdout.splitlines()
    return [p for p in out if os.path.basename(p) == base]


def main():
    changed = []
    for line in git("diff", "--name-status", f"{SRC}..HEAD").stdout.splitlines():
        st, path = line.split("\t", 1)
        changed.append((st, path))

    arch_tree = git("ls-tree", "-r", "--name-only", DST).stdout.splitlines()
    arch_set = set(arch_tree)

    print(f"本批改动文件：{len(changed)} 个（{SRC}..HEAD）\n")
    print(f"{'状态':4s} {'路径':52s} {'arch落点':46s} {'两侧体量(+/−)':>14s}")
    print("-" * 130)

    port, direct, missing = [], [], []
    for st, path in changed:
        if path in arch_set:
            nums = git("diff", "--numstat", f"HEAD:{path}", f"{DST}:{path}").stdout.strip()
            size = nums.replace("\t", "/") if nums else "0/0"
            print(f"{st:4s} {path:52s} {'同名同路径':46s} {size:>14s}")
            direct.append((path, size))
            continue
        cands = basename_candidates(path)
        if cands:
            dst_path = cands[0]
            nums = git("diff", "--numstat", f"HEAD:{path}", f"{DST}:{dst_path}").stdout.strip()
            size = nums.replace("\t", "/") if nums else "0/0"
            print(f"{st:4s} {path:52s} {dst_path:46s} {size:>14s}")
            port.append((path, dst_path, size))
        else:
            print(f"{st:4s} {path:52s} {'【无落点/已拆分】':46s} {'-':>14s}")
            missing.append((st, path))

    print("\n--- 目标线是否已有本批等价内容（grep 标记计数）---")
    for tag, keys in MARKERS.items():
        hits = 0
        for p in arch_tree:
            if not p.endswith((".py", ".js", ".json", ".html")):
                continue
            if "/tests/" in p or p.startswith("tests/") or "static/help.html" in p:
                continue
            blob = git("show", f"{DST}:{p}", text=True).stdout or ""
            if any(k in blob for k in keys):
                hits += 1
        print(f"{tag:8s} 命中文件数={hits}")

    print("\n--- 汇总 ---")
    print(f"同名同路径可直接 apply：{len(direct)} 个")
    print(f"改名/搬目录，需改路径 apply：{len(port)} 个")
    print(f"目标线无落点（模块已拆分/删除）：{len(missing)} 个")
    for st, p in missing:
        print(f"    {st} {p}")


if __name__ == "__main__":
    main()