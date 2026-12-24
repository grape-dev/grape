#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docs 开源合规敏感值检查（防回归）。

扫描 docs/** 下的 markdown/文本，命中内部凭据/账号/资产/运维信息即报错并给出 文件:行。
对齐 scripts/check-*.py 风格；由 scripts/check-all.sh 汇总调用。

用法：python scripts/check-doc-redaction.py [--dir docs]
      python scripts/check-doc-redaction.py --diff <base-sha>    # PR 门禁：只扫 base..HEAD 新增行
      python scripts/check-doc-redaction.py --files a.md b.js    # 定向整文件扫描
"""
import os
import re
import sys

DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs")

# 命中即判定泄漏的内部值模式（逐个精评，避免误伤架构常量）
PATTERNS = [
    (re.compile(r"oc_[0-9a-fA-F]{16,}"), "飞书群/会话 chat_id"),
    (re.compile(r"\bAgentL_[0-9A-Za-z]+\b"), "引擎凭据名"),
    (re.compile(r"opencode-cred\d*|codearts-cred\d*"), "引擎凭据名"),
    (re.compile(r"/root/grape-workspaces|/root/grape\b|/opt/grape\b|/home/[A-Za-z0-9_.-]+/"), "服务器内部绝对路径"),
    (re.compile(r"\b121\.36\.33\.\d{1,3}\b"), "生产公网 IP"),
    # 弹性公网 EIP / 私网段（2026-11-09 PR #1077 评审补：原规则只覆盖单一生产公网 IP）
    (re.compile(r"\b124\.70\.\d{1,3}\.\d{1,3}\b"), "弹性公网 IP（EIP）"),
    # devbox 隧道网关 EIP 段（2026-11-17 PR #1507 第 6 轮合规复核：devbox_dns.py
    # docstring 曾以 110.41.x.x 作示例绕过 121.36/124.70 两条规则漏检）
    (re.compile(r"\b110\.41\.\d{1,3}\.\d{1,3}\b"), "弹性公网 IP（EIP，devbox 网关段）"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    (re.compile(r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "内网 IP（RFC1918）"),
    # 资产编号（零前缀主机别名编号段）：避免真实机器编号进公开文档
    # （主机别名零前缀段）；允许 worker-NNNN / hosts/NNNN 这类带分隔的写法，
    # 同时排除 chmod 0755/0600、0022 之类非资产数字（QA 第 5 轮健壮性项）。
    (re.compile(r"(?<!\d)00(?:0[1-9]|10)(?!\d)"), "资产编号（应改为 master-N / worker-N）"),
    (re.compile("topx" "topx" r"\.com"), "内部域名（规则表内拼装，源码不留明文）"),
    (re.compile(r"systemctl (restart|start|stop|status) grape"), "运维操作记录"),
    # 磁盘容量/使用率等运维事实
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

# 开源合规 1.2-1-8 整改：取消规则表文件的整文件豁免，改为**行级受限自检**——
# 本脚本仅豁免「规则定义行」（含 re.compile( 的行，形态正则本身携带示例文本属规则
# 构成部分）；其余行与普通文件同检。规则表不含明文敏感值。
SELF_EXEMPT = ()
_SELF_GUARD = "scripts/check-doc-redaction.py"


def _line_exempt(fp: str, line: str) -> bool:
    """受限自检：仅本脚本的规则定义行可豁免（其余任何行都不豁免）。"""
    return fp.replace("\\", "/").endswith(_SELF_GUARD) and "re.compile(" in line


def _exempt(path: str) -> bool:
    p = path.replace("\\", "/")
    return any(p.endswith(x) or x in p for x in SELF_EXEMPT)


def scan_files(files: list) -> list:
    """按显式文件清单扫描（PR 门禁用：只查本次变更的代码与文档）。"""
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


def scan_diff(base: str) -> tuple:
    """只扫描 git diff base..HEAD 的新增行（PR 门禁口径：只审本次引入内容）。

    返回 (hits, stats)；stats = {"files": 变更文件数, "added": 新增行数}，供门禁回显
    变更文件数取 diff --name-only，涵盖删除、二进制与纯重命名；新增行数只从
    -U0 的新增行累计。扫描范围固定为 base..HEAD，与回显口径一致，不受工作区
    未提交改动影响。

    全文件扫描会把文件里的存量行也算违规（历史代码本来就是内部仓库口径），
    反而让门禁无法接入 CI。这里用 `git diff -U0` 取新增行做精确判定。
    """
    import subprocess

    try:
        out = subprocess.run(
            ["git", "diff", "-U0", base, "HEAD", "--", "."],
            capture_output=True, text=True, check=True,
        ).stdout
        changed = subprocess.run(
            ["git", "diff", "--name-only", base, "HEAD", "--", "."],
            capture_output=True, text=True, check=True,
        ).stdout
    except Exception as e:  # pragma: no cover
        # 不能静默返回空：浅克隆/base 写错时会假阴性（QA 第 5 轮健壮性项）。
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
            # @@ -a,b +c,d @@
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
    # 定向文件用法：check-doc-redaction.py --files docs/a.md ...
    elif args and args[0] == "--files":
        files = args[1:]
        if not files:
            print("--files 需要至少一个文件路径", file=sys.stderr)
            return 2
        hits = scan_files(files)
    else:
        d = DEFAULT_DIR
        if len(args) >= 2 and args[0] == "--dir":
            d = os.path.abspath(args[1])
        elif len(args) == 1 and args[0] != "--dir":
            d = args[0]
        hits = scan(d)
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