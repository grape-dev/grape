#!/usr/bin/env python3
import argparse
import glob
import io
import os
import re
import subprocess
import sys
import tokenize

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TARGET_FILES = ["src/api/db_setup.py"] + sorted(
    os.path.relpath(p, REPO_ROOT)
    for p in glob.glob(os.path.join(REPO_ROOT, "scripts", "migrations", "*.py"))
)

_DESTRUCTIVE_RE = re.compile(
    r"\b(DROP\s+COLUMN|RENAME\s+COLUMN|MODIFY\s+COLUMN|"
    r"DROP\s+TABLE|RENAME\s+TABLE|TRUNCATE\s+TABLE)\b"
    r"|\bALTER\s+TABLE\s+\S+\s+RENAME\s+TO\b", re.IGNORECASE)
_COLLECTED_RE = re.compile(r"_destructive_ddl\s*\(", re.IGNORECASE)
_CLEANUP_DECL_RE = re.compile(
    r"register_migration\s*\(|kind\s*=\s*[\"']cleanup[\"']|[\"']cleanup[\"']\s*,",
    re.IGNORECASE)
_MEMBERSHIP_RE = re.compile(
    r"[\"'](DROP|RENAME|MODIFY|TRUNCATE)\s+(COLUMN|TABLE)[\"']\s+in\b",
    re.IGNORECASE)


def _paren_balance(line: str) -> int:
    return line.count("(") - line.count(")")


def _hidden_lines(path: str) -> set:
    rc, src = _git("show", f"HEAD:{path}")
    if rc != 0:
        return set()
    hidden = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT):
                hidden.update(range(tok.start[0], tok.end[0] + 1))
    except (tokenize.TokenError, IndentationError):
        pass
    return hidden


def _classify_added_lines(added):
    violations = []
    collected_depth = 0
    hidden_cache = {}
    in_docstring = False
    for item in added:
        if isinstance(item, str):
            path, lineno, ln = "", None, item
        elif len(item) == 2:
            path, ln = item
            lineno = None
        else:
            path, lineno, ln = item
        if lineno is not None and lineno < 0:
            collected_depth = 0
            continue
        stripped = ln.strip()
        tri = (ln.count('"""') + ln.count("'''")) % 2 == 1
        if collected_depth > 0:
            collected_depth = max(collected_depth + _paren_balance(ln), 0)
            continue
        if lineno is None:
            if in_docstring:
                if tri:
                    in_docstring = False
                continue
            if stripped.startswith("#"):
                continue
            if tri:
                in_docstring = True
                continue
        else:
            if path not in hidden_cache:
                hidden_cache[path] = _hidden_lines(path)
            if lineno in hidden_cache[path] or stripped.startswith("#"):
                continue
        if _MEMBERSHIP_RE.search(ln):
            continue
        if _COLLECTED_RE.search(ln) or _CLEANUP_DECL_RE.search(ln):
            collected_depth = max(_paren_balance(ln), 0)
            continue
        if not _DESTRUCTIVE_RE.search(ln):
            continue
        violations.append(stripped)
    return violations


def _git(*args):
    out = subprocess.run(["git", "-C", REPO_ROOT, *args],
                         capture_output=True, text=True)
    return out.returncode, out.stdout


def _ref_exists(ref: str) -> bool:
    """ref 能否解析成提交。

    与 `scripts/check_metric_collectable.py` 的同名函数同口径：`rev-parse
    --verify --quiet` 在 ref 不存在时返回非 0 且不打印，也不会去取对象内容
    （blobless 部分克隆下比 `git show` 少一次网络往返）。
    """
    if not ref:
        return False
    rc, out = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return rc == 0 and bool(out.strip())


def _repo_default_branch() -> str:
    """仓库默认分支名。解析不出来返回 ""，由调用方 fail-closed。

    刻意不回退到「当前分支」：拿 HEAD 自己跟自己 diff 会得到空 diff，等于永远
    PASS —— 那正是本脚本注释里反复强调的 fail-open。
    """
    rc, out = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if rc == 0 and out.strip():
        name = out.strip()
        return name.split("/", 1)[1] if name.startswith("origin/") else name
    for cand in ("main", "master"):
        if _ref_exists(f"origin/{cand}"):
            return cand
    return ""


def _detect_base() -> tuple:
    """(base, source)。给 `_resolve_base` 用，调用方一律解包两个值。"""
    for env_name in ("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "GRAPE_WORK_BRANCH"):
        val = os.environ.get(env_name, "").strip()
        if val and val != "HEAD":
            return val, "pr_metadata"
    return _repo_default_branch(), "default_branch"


def _parse_args(argv):
    """命令行解析：`--base` 优先，位置参数为旧写法。

    用 argparse 而非手写扫描：手写扫描不跳过选项值（`--base-source pr_metadata`
    的 `pr_metadata` 会被当成位置 base），选项缺值时也静默回退默认分支。argparse
    对缺值/空值直接退出码 2，与「base 不可解析 → FAIL」一致。
    """
    parser = argparse.ArgumentParser(
        prog="check-destructive-ddl",
        description="检查 diff 新增的破坏性 DDL（DROP/RENAME/MODIFY COLUMN、"
                    "DROP/RENAME/TRUNCATE TABLE）是否经 _destructive_ddl/cleanup 收口。")
    parser.add_argument("base_ref", nargs="?", default="",
                        help="diff 基线（旧位置参数写法，等价 --base）")
    parser.add_argument("--base", default=None,
                        help="diff 基线：分支名 / 远端引用 / SHA")
    parser.add_argument("--base-source", default=None,
                        help="基线来源标签（cli / pr_metadata / default_branch，回显用）")
    args = parser.parse_args(argv[1:])
    for flag, val in (("--base", args.base), ("--base-source", args.base_source)):
        if val is not None and not val.strip():
            parser.error(f"argument {flag}: 值为空")
    return args


def _resolve_base(argv):
    """返回 (base, source)；显式入参优先，缺省自动探测。"""
    args = _parse_args(argv)
    base = (args.base or args.base_ref or "").strip()
    if base:
        return base, (args.base_source or "cli").strip()
    return _detect_base()


def _diff_ref_candidates(base: str) -> list:
    """`git diff` / `rev-list` 的引用候选：远端优先（origin/<base> 为审查基线最新 tip）。"""
    if base.startswith("origin/"):
        return [base, base[len("origin/"):]]
    return [f"origin/{base}", base]


def _diff_ref(base: str):
    """返回实际可用的 diff 引用；全部候选不存在时返回 (None, error)。"""
    candidates = _diff_ref_candidates(base)
    for ref in candidates:
        if _ref_exists(ref):
            return ref, None
    return None, (f"无法 diff base={base}（{' / '.join(candidates)} 均不存在）。"
                  f"PR 门禁必须传入被审 PR 的 base（--base <base.sha|base.ref> / "
                  f"GRAPE_PR_DIFF / CI 目标分支），base 不可解析按 FAIL 处理，不做 fail-open。")


def _added_lines(base: str):
    rc, out = _git("diff", f"origin/{base}...HEAD", "--", *TARGET_FILES,
                   "--unified=0")
    if rc != 0:
        rc, out = _git("diff", f"{base}...HEAD", "--", *TARGET_FILES, "--unified=0")
        if rc != 0:
            return [], (f"无法 diff base={base}（origin/{base} 与本地 {base} 均不存在）。"
                        f"CI 必须传入目标分支（参数 / CI_MERGE_REQUEST_TARGET_BRANCH_NAME / "
                        f"GRAPE_WORK_BRANCH），base 不可解析按 FAIL 处理，不做 fail-open。")
    lines = []
    cur_file = ""
    new_lineno = 0
    for ln in out.splitlines():
        if ln.startswith("+++ b/"):
            cur_file = ln[len("+++ b/"):].strip()
        elif ln.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,\d+)?", ln)
            new_lineno = int(m.group(1)) if m else 0
            lines.append((cur_file, -1, ln))
        elif ln.startswith("+") and not ln.startswith("+++"):
            lines.append((cur_file, new_lineno, ln[1:]))
            new_lineno += 1
    return lines, None


def _commit_count(base: str) -> int:
    """`base...HEAD` 变更集（merge-base(base, HEAD)..HEAD）的提交数；不可计算返回 -1。

    与 `_added_lines` 的 `base...HEAD` diff 口径一致：计入的是 merge-base 之后
    HEAD 独有的提交，即 diff 实际覆盖的增量——不是 `base..HEAD`（base 非 HEAD 祖先
    时会多算 base 侧提交），也不是 `base...HEAD`（对称差会算入 base 侧独有提交）。
    """
    ref, err = _diff_ref(base)
    if err:
        return -1
    rc, mb = _git("merge-base", ref, "HEAD")
    if rc != 0 or not mb.strip():
        return -1
    rc, out = _git("rev-list", "--count", f"{mb.strip()}..HEAD")
    if rc == 0 and out.strip():
        return int(out.strip())
    return -1


def main(argv):
    base, source = _resolve_base(argv)
    if not base:
        print("[check-destructive-ddl] FAIL：无法确定 diff 基线（未给 --base，"
              "GRAPE_PR_DIFF / CI 目标分支 / 仓库默认分支均缺失）。"
              "PR 门禁须以被审 PR 的 base 显式传入 --base。")
        return 2
    added, err = _added_lines(base)
    if err:
        print(f"[check-destructive-ddl] FAIL：{err}")
        return 2
    count = _commit_count(base)
    print(f"[check-destructive-ddl] INFO：diff 基线 base={base}（来源 {source}），"
          f"base...HEAD 变更集提交数={count if count >= 0 else '不可计算'}")
    if not added:
        print(f"[check-destructive-ddl] PASS（base={base}，来源 {source}，无新增行）")
        return 0

    norm = []
    for t in added:
        if isinstance(t, str):
            norm.append(("", None, t))
        elif len(t) == 2:
            norm.append((t[0], None, t[1]))
        else:
            norm.append(tuple(t))
    added = norm
    migration_ddl = [(f, l) for f, _n, l in added
                     if f.startswith("scripts/migrations/") and _DESTRUCTIVE_RE.search(l)]
    added = [t for t in added if not t[0].startswith("scripts/migrations/")]

    violations = _classify_added_lines(added)

    if migration_ddl:
        print(f"[check-destructive-ddl] INFO：scripts/migrations/ 受控通道内新增危险 DDL "
              f"{len(migration_ddl)} 行（一次性迁移脚本，逐文件评审）：")
        for f, l in migration_ddl:
            print(f"  [{f}] + {l.strip()[:100]}")
    if violations:
        print("[check-destructive-ddl] FAIL：以下新增的破坏性 DDL 未走 _destructive_ddl()"
              " 收口或 cleanup 声明块：")
        for v in violations:
            print(f"  + {v}")
        print("修复方式：改经 _destructive_ddl(c, <ddl>, kind_hint=\"cleanup\") 执行，"
              "或以 register_migration(..., kind=\"cleanup\", ...) 登记。")
        return 1
    print(f"[check-destructive-ddl] PASS（base={base}，来源 {source}，新增危险 DDL 均已收口）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))