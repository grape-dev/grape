"""把 weekly-10..HEAD 压平成纯线性（保留每个提交的树与说明，含 merge commit 的冲突解决结果）。

做法：按 topo 顺序逐提交重建，父链只保留前一个重建提交；merge commit 被替换成
普通提交（树 = 该 merge 的树，因此解冲突的成果不会丢）。
不产生任何内容变化：结束后 `git diff <新头> <旧头>` 必须为空。
"""
import os
import subprocess
import sys

BASE = sys.argv[1] if len(sys.argv) > 1 else "gitcode/weekly-10"
OLD = sys.argv[2] if len(sys.argv) > 2 else "HEAD"


def run(*args):
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"FAILED: {' '.join(args)}\n{r.stderr}")
    return r.stdout.strip()


subprocess.run(["git", "checkout", "-q", "--detach", BASE], check=True)

commits = run("git", "rev-list", "--reverse", "--topo-order", f"{BASE}..{OLD}").split()
parent = run("git", "rev-parse", BASE)
for c in commits:
    tree = run("git", "rev-parse", c + "^{tree}")
    msg = run("git", "log", "-1", "--pretty=%B", c)
    meta = run("git", "log", "-1", "--pretty=%an|%ae|%aD|%cn|%ce|%cD", c).split("|")
    env = dict(os.environ,
               GIT_AUTHOR_NAME=meta[0], GIT_AUTHOR_EMAIL=meta[1], GIT_AUTHOR_DATE=meta[2],
               GIT_COMMITTER_NAME=meta[3], GIT_COMMITTER_EMAIL=meta[4], GIT_COMMITTER_DATE=meta[5])
    r = subprocess.run(["git", "commit-tree", tree, "-p", parent, "-F", "-"],
                       input=msg + "\n", capture_output=True, text=True, env=env)
    parent = r.stdout.strip()
    if not parent:
        raise SystemExit(f"commit-tree failed at {c}: {r.stderr}")

print(parent)