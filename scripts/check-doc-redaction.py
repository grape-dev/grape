#!/usr/bin/env python3
import os
import re
import subprocess
import sys

DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs")

PATTERNS = [
    (re.compile(r"oc_[0-9a-fA-F]{16,}"), "飞书群/会话 chat_id"),
    (re.compile(r"\bAgentL_[0-9A-Za-z]+\b"), "引擎凭据名"),
    (re.compile(r"opencode-cred\d*|codearts-cred\d*"), "引擎凭据名"),
    (re.compile(r"/root/grape-workspaces|/root/grape\b|/opt/grape\b|/home/[A-Za-z0-9_.-]+/"), "服务器内部绝对路径"),
    (re.compile(r"\b121\.36\.33\.\d{1,3}\b"), "生产公网 IP"),
    (re.compile(r"\b124\.70\.\d{1,3}\.\d{1,3}\b"), "弹性公网 IP（EIP）"),
    (re.compile(r"\b110\.41\.\d{1,3}\.\d{1,3}\b"), "弹性公网 IP（EIP，devbox 网关段）"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    (re.compile(r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    (re.compile(r"(?<!\d)00(?:0[1-9]|10)(?!\d)"), "资产编号（应改为 master-N / worker-N）"),
    (re.compile("topx" "topx" r"\.com"), "内部域名（规则表内拼装，源码不留明文）"),
    (re.compile(r"systemctl (restart|start|stop|status) grape"), "运维操作记录"),
    (re.compile(r"磁盘[^。\n]{0,12}([0-9]{2,3}\s*%|\d+\s*(GB|TB))"), "磁盘容量/使用率运维事实"),
    (re.compile(r"\b#\s?2337\b|\b#\s?2338\b"), "内部事故编号"),
    (re.compile(r"1ccb996a[0-9a-f\-]*"), "真实 conversation id"),
]

def scan(path: str) -> list:
    hits = []
    for root, _dirs, files in os.walk(path):
        for fn in files:
            if not (fn.endswith(".md") or fn.endswith(".txt")):
                continue
            fp = os.path.join(root, fn)
            if _exempt(fp):
                continue
            try:
                with open(fp, encoding="utf-8") as f:
                    lines = f.readlines()
            except Exception:
                continue
            for ln, line in enumerate(lines, 1):
                if _line_exempt(fp, line):
                    continue
                for rx, desc in PATTERNS:
                    if rx.search(line):
                        hits.append(f"{os.path.relpath(fp, path)}:{ln}  [{desc}]  {line.strip()[:100]}")
    return hits


SCAN_EXTS = (".md", ".txt", ".js", ".py", ".sh", ".html", ".json", ".yaml", ".yml")

SELF_EXEMPT = ()
_SELF_GUARD = "scripts/check-doc-redaction.py"


def _line_exempt(fp: str, line: str) -> bool:
    return fp.replace("\\", "/").endswith(_SELF_GUARD) and "re.compile(" in line


def _exempt(path: str) -> bool:
    p = path.replace("\\", "/")
    return any(p.endswith(x) or x in p for x in SELF_EXEMPT)


def scan_files(files: list) -> list:
    hits = []
    for fp in files:
        if not fp.endswith(SCAN_EXTS) or _exempt(fp):
            continue
        try:
            with open(fp, encoding="utf-8") as f:
                lines = f.readlines()
        except Exception:
            continue
        for ln, line in enumerate(lines, 1):
            if _line_exempt(fp, line):
                continue
            for rx, desc in PATTERNS:
                if rx.search(line):
                    hits.append(f"{fp}:{ln}  [{desc}]  {line.strip()[:100]}")
    return hits


def scan_diff(base: str) -> list:
    try:
        out = subprocess.run(
            ["git", "diff", "-U0", base, "HEAD", "--", "."],
            capture_output=True, text=True, check=True,
        ).stdout
        changed = subprocess.run(
            ["git", "diff", "--name-only", base, "HEAD", "--", "."],
            capture_output=True, text=True, check=True,
        ).stdout
    except Exception as e:
        print(f"git diff failed for base '{base}': {e}", file=sys.stderr)
        raise
    hits = []
    cur_file = ""
    new_ln = 0
    added = 0
    for line in out.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
            continue
        if line.startswith("@@"):
            try:
                new_ln = int(line.split("+")[1].split(",")[0].split(" ")[0])
            except Exception:
                new_ln = 0
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
            if _exempt(cur_file):
                new_ln += 1
                continue
            content = line[1:]
            if not _line_exempt(cur_file, content):
                for rx, desc in PATTERNS:
                    if rx.search(content):
                        hits.append(f"{cur_file}:{new_ln}  [{desc}]  {content.strip()[:100]}")
            new_ln += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        else:
            new_ln += 1
    return hits, {"files": len([p for p in changed.splitlines() if p.strip()]), "added": added}


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _ref_exists(ref: str) -> bool:
    return bool(_git("rev-parse", "--verify", "--quiet", ref).strip())


def _default_base() -> str:
    explicit = (os.environ.get("GRAPE_PR_DIFF") or "").strip()
    if explicit:
        return explicit
    pr_base = (os.environ.get("GRAPE_PR_BASE") or "").strip()
    if pr_base:
        return pr_base
    for env in ("GRAPE_WORK_BRANCH", "GITHUB_BASE_REF"):
        name = (os.environ.get(env) or "").strip()
        if not name:
            continue
        ref = name if name.startswith("origin/") else f"origin/{name}"
        if _ref_exists(ref):
            return ref
    origin_head = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").strip()
    if origin_head and _ref_exists(origin_head):
        return origin_head
    return ""


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--diff":
        if len(args) < 2 or not args[1].strip():
            print(
                "--diff 需要 base 引用（如 PR 的 base sha），缺参不扫描会让门禁空转：\n"
                "  python3 scripts/check-doc-redaction.py --diff <base-sha>",
                file=sys.stderr,
            )
            return 2
        base = args[1].strip()
        try:
            hits, stats = scan_diff(base)
        except Exception:
            print("docs-redaction: FAILED (cannot compute diff; check base ref / shallow clone)",
                  file=sys.stderr)
            return 2
        print(f"docs-redaction: 扫描范围 diff {base}..HEAD 扫 {stats['files']} 个文件 / {stats['added']} 行新增")
    elif args and args[0] == "--files":
        files = args[1:]
        if not files:
            print("--files 需要至少一个文件路径", file=sys.stderr)
            return 2
        hits = scan_files(files)
    elif args:
        d = DEFAULT_DIR
        if len(args) >= 2 and args[0] == "--dir":
            d = os.path.abspath(args[1])
        elif len(args) == 1 and args[0] != "--dir":
            d = args[0]
        hits = scan(d)
    else:
        base = _default_base()
        if not base:
            print(
                "无法解析 diff 基线（GRAPE_PR_DIFF / GRAPE_PR_BASE / GRAPE_WORK_BRANCH / "
                "GITHUB_BASE_REF / origin HEAD 均不可用）：\n"
                "  python3 scripts/check-doc-redaction.py --diff <base-sha>\n"
                "  python3 scripts/check-doc-redaction.py --files <paths>\n"
                "  python3 scripts/check-doc-redaction.py --dir <dir>",
                file=sys.stderr,
            )
            return 2
        try:
            hits, stats = scan_diff(base)
        except Exception:
            print("docs-redaction: FAILED (cannot compute diff; check base ref / shallow clone)",
                  file=sys.stderr)
            print(
                "  python3 scripts/check-doc-redaction.py --diff <base-sha>\n"
                "  python3 scripts/check-doc-redaction.py --files <paths>\n"
                "  python3 scripts/check-doc-redaction.py --dir <dir>",
                file=sys.stderr,
            )
            return 2
        print(f"docs-redaction: 扫描范围 diff {base}..HEAD 扫 {stats['files']} 个文件 / {stats['added']} 行新增")
    if hits:
        print("docs 敏感值检查未通过（禁止将下列内容合入开源分支）：")
        for h in hits:
            print("  " + h)
        print(f"\n共 {len(hits)} 处，请脱敏（占位符）或移出公开分支后重跑。")
        return 1
    print("docs-redaction: OK（无内部凭据/账号/资产/运维信息）")
    return 0


if __name__ == "__main__":
    sys.exit(main())