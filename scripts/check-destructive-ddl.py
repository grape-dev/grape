#!/usr/bin/env python3
"""Issue #536 · 危险 DDL CI/pre-commit 卡点。

规则：db_setup.py diff 中**新出现的** DROP/RENAME/MODIFY COLUMN 语句必须出现在
_cleanup 声明块内——即满足以下任一：
  a) 出现在 `_destructive_ddl(...)` 调用的参数行内（唯一入口）；
  b) 出现在 kind="cleanup" 的注册表声明行附近（register_migration(..., "cleanup", ...)）。

检查范围：`git diff <base>...HEAD` 中 src/api/db_setup.py 与 scripts/migrations/*.py 的**新增行**
（`<base>` 可为分支名、远端引用或 SHA；禁止全历史扫描——历史内联语句是 legacy-stamp
打包内容，不在本次整改范围）。

base 解析（#6575）：
  1. 显式入参 `--base <ref/sha>`（或唯一位置参数）；`--base-source` 标注来源标签；
     选项缺值/空值属用法错误，argparse 直接退出码 2，不回退默认分支；
  2. `GRAPE_PR_DIFF`——被审 PR 的 base sha；
  3. CI 目标分支环境变量 CI_MERGE_REQUEST_TARGET_BRANCH_NAME / GITHUB_BASE_REF；
  4. 仓库默认分支（origin/HEAD 指向，缺失时探测 origin/dev|main|master）。
  `GRAPE_WORK_BRANCH` 是工位工作分支，不是被审 PR 的 base，不作 diff 基线。
  base 不可解析（无显式入参、无上述环境变量、默认分支探测失败，或所有候选引用
  均不存在）→ **FAIL（退出码 2）**，不允许 fail-open 放行（否则非法 DDL 静默通过 CI）。

用法（选项缺值直接以退出码 2 结束，不当作「未给 base」回退默认分支）：
  python3 scripts/check-destructive-ddl.py                 # 自动探测 base
  python3 scripts/check-destructive-ddl.py --base origin/dev
                                                           # 显式指定 base
  python3 scripts/check-destructive-ddl.py weekly-09       # 位置参数写法（兼容旧用法）

退出码：0 = 通过；1 = 发现未收口的新增危险 DDL；2 = 环境/用法错误（含 base 不可解析）。
pre-commit 接入（仓库暂无 .pre-commit-config.yaml，本地 hook 手动安装）：
  ln -sf ../../scripts/check-destructive-ddl.py .git/hooks/pre-commit
"""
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

# 危险 DDL 形态（大小写不敏感；行内匹配）
# 列级 + 表级都要覆盖：表级形态（DROP/RENAME TABLE、ALTER ... RENAME TO）一旦漏掉，
# 把重建迁移回退成裸 DDL 时 CI 仍全绿（评审 G-1）。
_DESTRUCTIVE_RE = re.compile(
    r"\b(DROP\s+COLUMN|RENAME\s+COLUMN|MODIFY\s+COLUMN|"
    r"DROP\s+TABLE|RENAME\s+TABLE|TRUNCATE\s+TABLE)\b"
    r"|\bALTER\s+TABLE\s+\S+\s+RENAME\s+TO\b", re.IGNORECASE)
# 收口形态 a：_destructive_ddl( 调用行
_COLLECTED_RE = re.compile(r"_destructive_ddl\s*\(", re.IGNORECASE)
# 收口形态 b：cleanup 声明（注册表登记行）
_CLEANUP_DECL_RE = re.compile(
    r"register_migration\s*\(|kind\s*=\s*[\"']cleanup[\"']|[\"']cleanup[\"']\s*,",
    re.IGNORECASE)
# 探测逻辑行（'DROP COLUMN' in sql 之类的成员判断，非 DDL 语句本身）
_MEMBERSHIP_RE = re.compile(
    r"[\"'](DROP|RENAME|MODIFY|TRUNCATE)\s+(COLUMN|TABLE)[\"']\s+in\b",
    re.IGNORECASE)


def _paren_balance(line: str) -> int:
    return line.count("(") - line.count(")")


def _hidden_lines(path: str) -> set:
    """文件里属于 STRING / COMMENT 令牌的行号（1 基）。

    按令牌判断而不是「三引号出现次数奇偶」——后者在 diff hunk 从 docstring 中间开始
    时状态是错的（hunk 里看不到开头的 `\"\"\"`），把 docstring 正文当代码扫，
    实测误报 db_setup.py 里一句 `ALTER TABLE ... RENAME TO` 说明文字（2026-11-13）。
    """
    rc, src = _git("show", f"HEAD:{path}")
    if rc != 0:
        return set()
    hidden = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT):
                hidden.update(range(tok.start[0], tok.end[0] + 1))
    except (tokenize.TokenError, IndentationError):
        pass  # 语法不完整时退化为只跳过显式注释行，不误判为通过
    return hidden


def _classify_added_lines(added):
    """按序状态机解析新增行，返回未收口的危险 DDL 行。

    added 项可为 (file, lineno, text) / (file, text) / text：
    - 带 lineno 时用 tokenize 精确屏蔽字符串与注释行（真实 diff 路径）；
    - 不带 lineno（单元测试/旧调用点）时退回「三引号奇偶」启发式。
    lineno < 0 表示 hunk 边界（括号深度不可跨 hunk 推断，遇到就归零）。
    """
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
        # 收口形态行先登记括号深度（开括号行本身可不含 DDL 关键词）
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
    rc, _ = _git("rev-parse", "--verify", "--quiet", ref)
    return rc == 0


def _repo_default_branch() -> str:
    """仓库默认分支；全部候选缺失返回空串（交由调用方 FAIL）。"""
    rc, out = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    ref = out.strip()
    if rc == 0 and ref:
        return ref[len("origin/"):] if ref.startswith("origin/") else ref
    # origin/HEAD 在 worktree / 浅克隆里常缺失，按常见默认分支名探测现存引用
    for cand in ("dev", "main", "master"):
        if _ref_exists(f"origin/{cand}") or _ref_exists(cand):
            return cand
    return ""


def _detect_base():
    """解析 diff 基线及来源：PR base > CI 目标分支 > 仓库默认分支。

    返回 (base, source)，source ∈ {pr_metadata, default_branch}。
    不读 GRAPE_WORK_BRANCH：它是工位工作分支，不是被审 PR 的 base。
    """
    pr_base = os.environ.get("GRAPE_PR_DIFF", "").strip()
    if pr_base:
        return pr_base, "pr_metadata"
    for env_name in ("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "GITHUB_BASE_REF"):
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
    """diff 中目标文件的新增行（带 + 前缀去除）。

    返回 (lines, error)。base 无法解析（候选引用均不存在）时 error 非空——
    调用方必须 FAIL（QA-Impt：不允许 fail-open 放行）。
    """
    ref, err = _diff_ref(base)
    if err:
        return [], err
    rc, out = _git("diff", f"{ref}...HEAD", "--", *TARGET_FILES, "--unified=0")
    if rc != 0:
        return [], f"无法 diff {ref}...HEAD（git diff 退出码 {rc}）"
    lines = []
    cur_file = ""
    new_lineno = 0
    for ln in out.splitlines():
        if ln.startswith("+++ b/"):
            cur_file = ln[len("+++ b/"):].strip()
        elif ln.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,\d+)?", ln)
            new_lineno = int(m.group(1)) if m else 0
            # hunk 边界：括号深度/文档状态不能跨 hunk 继承（-1 为哨兵行号）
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
    # 回显实际使用的 base、来源与 diff 变更集提交数：基线取错时 review 侧一眼可辨（#6575）
    count = _commit_count(base)
    print(f"[check-destructive-ddl] INFO：diff 基线 base={base}（来源 {source}），"
          f"base...HEAD 变更集提交数={count if count >= 0 else '不可计算'}")
    if not added:
        print(f"[check-destructive-ddl] PASS（base={base}，来源 {source}，无新增行）")
        return 0

    # QA 复审 M-2：scripts/migrations/ 是一次性迁移脚本——受控通道（常量驱动的
    # 表/列名、逐文件人工评审），其中的危险 DDL 不适用 db_setup 的
    # _destructive_ddl/cleanup 收口形态；单独计数报告，不判违规。
    # 归一成 (file, lineno, text)：兼容测试/旧调用点给出的 (file, text) 与裸文本。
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