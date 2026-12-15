#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全仓明文密钥扫描（防回归）。

2026-10-21 审计起因：脚本里明文硬编码的 OBS AK/SK 随开源清洗分支 weekly-07-clean 与
发布包外泄，而此前的 docs 脱敏检查（check-doc-redaction.py）只扫 docs/**、也没有密钥
模式，所以**没有任何守卫**拦住它。本脚本把扫描面扩到全仓跟踪文件，专查密钥类明文。

扫描范围：git 跟踪文件（默认），可用 --dir 指定目录；跳过二进制/产物目录。
豁免：行内注释 `secrets-check: allow`（用于文档/测试里的"模式本身"或占位示例）。

用法：
    python scripts/check-secrets.py            # 扫全仓跟踪文件
    python scripts/check-secrets.py --dir docs # 只扫某目录
退出码：0 = 通过；1 = 命中（逐条打印 文件:行）。
"""
import argparse
import os
import re
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 命中即判定为明文密钥（逐条精评，避免误伤普通常量/哈希）
PATTERNS = [
    (re.compile(r"\bHPU[A-Z0-9]{17}\b"), "华为云 Access Key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS Access Key"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "AWS 临时 Access Key"),
    (re.compile(r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "GitHub 细粒度 PAT"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "私钥块"),
    # 显式赋值形态：-k=<40>、secret_key/secretAccessKey/sk = <32+>
    (re.compile(r"-k=[A-Za-z0-9/+]{32,}"), "obsutil -k 明文 Secret Key"),
    (re.compile(r"(?:\bsecret[_-]?key\b|\bsecretAccessKey\b|\bsk\b)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9/+]{32,}",
                re.IGNORECASE), "Secret Key 明文赋值"),
    # access_key = <20 位大写数字串>（华为 AK 常见形态）
    (re.compile(r"(?:\baccess[_-]?key(?:_id)?\b|\bak\b)['\"]?\s*[:=]\s*['\"]?[A-Z0-9]{20}\b",
                re.IGNORECASE), "Access Key 明文赋值"),
]

# ── Issue #5993 C 档：INSERT/UPDATE 字面量中的 *_secret/*token* 明文 ──────────
# 存量扫描只按单行正则；密钥被直接写进 SQL 字面量时（INSERT ... VALUES('plain')
# / UPDATE ... SET token='plain'）同样会入库，必须单独识别。默认告警（先跑一周），
# ``--enforce-sql-secrets`` 后阻断。
SQL_TOKEN_COL_RE = re.compile(r"\b[A-Za-z0-9_]*(?:secret|token)[A-Za-z0-9_]*\b",
                              re.IGNORECASE)
_QUOTED = r"(?:'([^']{1,300})'|\"([^\"]{1,300})\")"
SQL_UPDATE_SET_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*" + _QUOTED, re.IGNORECASE)
SQL_INSERT_COLS_RE = re.compile(
    r"\bINSERT\s+INTO\b[^()]*\(([^)]*)\)\s*VALUES\s*\(([^)]*)\)",
    re.IGNORECASE | re.DOTALL)
SQL_VALUE_RE = re.compile(_QUOTED)
SQL_PLACEHOLDER_RE = re.compile(r"^(?:%s|%\w+|\?[\w]*|:\w+|\$\d+|NULL)$", re.IGNORECASE)
SQL_STATEMENT_RE = re.compile(
    r"(?is)(?:\bINSERT\s+INTO\b[^;]*?\bVALUES\s*\([^)]*\)"
    r"|\bUPDATE\s+[A-Za-z_][\w.]*\s+SET\b.*?(?=\bWHERE\b|\bRETURNING\b|;|\Z))")
SQL_LITERAL_SLOT_RE = re.compile(
    r"^\s*(?:'((?:[^']|'')*)'|\"((?:[^\"]|\"\")*)\")\s*$", re.DOTALL)


def _looks_like_placeholder(value: str) -> bool:
    v = (value or "").strip()
    return (not v) or bool(SQL_PLACEHOLDER_RE.match(v)) or ("{" in v and "}" in v)


def _masked(value: str) -> str:
    return value[:8] + "…" if len(value) > 9 else value


def _split_value_slots(raw: str) -> list[tuple[str, int]]:
    """按顶层逗号切 VALUES(...) 槽位，保留占位符位置（Issue #5993 QA Critical）。

    旧实现只收集引号值，`VALUES (%s, 'secret')` 会让 secret 前移一格对齐到错误
    列（漏报），`VALUES ('hello')` 也会被判定为第一个 token 列（误报）。按槽位
    切分后，占位符/表达式占一个槽位、引号字面量占一个槽位，列序与值序一致。
    """
    slots: list[tuple[str, int]] = []
    start = 0
    in_quote = ""
    depth = 0
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_quote:
            if ch == in_quote:
                if i + 1 < n and raw[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            slots.append((raw[start:i], start))
            start = i + 1
        i += 1
    slots.append((raw[start:], start))
    return slots


def scan_sql_secret_literals(text: str) -> list[tuple]:
    """返回 [(行号, 脱敏片段)]：SQL 里 token/secret 列被赋了非占位字面量。"""
    out = []
    for stmt in SQL_STATEMENT_RE.finditer(text or ""):
        block = stmt.group(0)
        if not SQL_TOKEN_COL_RE.search(block):
            continue
        pairs: list[tuple[int, str]] = []
        # UPDATE ... SET token = 'literal'（也覆盖 MySQL 的 INSERT ... SET）
        for m in SQL_UPDATE_SET_RE.finditer(block):
            col = m.group(1)
            if not SQL_TOKEN_COL_RE.search(col):
                continue
            value = m.group(2) if m.group(2) is not None else m.group(3)
            if _looks_like_placeholder(value):
                continue
            pairs.append((stmt.start() + m.start(2), value))
        # INSERT INTO t (cols) VALUES (vals)：按列槽位对齐后只查 token/secret 列
        for m in SQL_INSERT_COLS_RE.finditer(block):
            cols = [c.strip().strip('`"') for c in m.group(1).split(",")]
            slot_base = stmt.start() + m.start(2)
            slots = _split_value_slots(m.group(2))
            for idx, col in enumerate(cols):
                if idx >= len(slots) or not SQL_TOKEN_COL_RE.search(col):
                    continue
                slot_text, slot_off = slots[idx]
                literal = SQL_LITERAL_SLOT_RE.match(slot_text)
                if not literal:
                    continue
                value = literal.group(1) if literal.group(1) is not None else literal.group(2)
                if _looks_like_placeholder(value):
                    continue
                value_off = literal.start(1) if literal.group(1) is not None else literal.start(2)
                pairs.append((slot_base + slot_off + value_off, value))
        for start, value in pairs:
            lineno = text.count("\n", 0, start) + 1
            out.append((lineno, f"SQL token/secret 明文 {_masked(value)}"))
    return out


ALLOW_MARK = "secrets-check: allow"
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "release", "staging", ".pytest_cache"}
SKIP_EXT = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".woff", ".woff2", ".ttf",
            ".zip", ".gz", ".tar", ".whl", ".pyc", ".pdf", ".so", ".bin", ".map"}
MAX_BYTES = 2 * 1024 * 1024


def tracked_files() -> list:
    try:
        out = subprocess.run(["git", "-C", REPO_ROOT, "ls-files"],
                             capture_output=True, text=True, check=True).stdout
        return [f for f in out.split("\n") if f.strip()]
    except Exception:
        return []


def walk_files(root: str) -> list:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            files.append(os.path.relpath(fp, REPO_ROOT))
    return files


def scan(rel_paths: list) -> list:
    hits = []
    for rel in rel_paths:
        if os.path.splitext(rel)[1].lower() in SKIP_EXT:
            continue
        fp = os.path.join(REPO_ROOT, rel)
        try:
            if os.path.getsize(fp) > MAX_BYTES:
                continue
            with open(fp, encoding="utf-8", errors="ignore") as fh:
                lines = fh.read().splitlines()
        except Exception:
            continue
        for idx, line in enumerate(lines, 1):
            if ALLOW_MARK in line:
                continue
            for rx, desc in PATTERNS:
                m = rx.search(line)
                if m:
                    snippet = line.strip()
                    # 命中片段脱敏：只留前缀，避免扫描输出本身把密钥打全
                    tok = m.group(0)
                    masked = tok[:10] + "…" if len(tok) > 12 else tok
                    hits.append((rel, idx, desc, masked, snippet[:80]))
                    break
        text = "\n".join(lines)
        # 豁免标记按行生效（Issue #5993 QA Optional）：整文件豁免会让一行标记
        # 放过同文件其它明文；逐条命中回查其所在行是否带 allow。
        for idx, masked in scan_sql_secret_literals(text):
            if ALLOW_MARK in lines[idx - 1]:
                continue
            hits.append((rel, idx, "SQL token/secret 明文", masked, ""))
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="全仓明文密钥扫描")
    ap.add_argument("--dir", action="append", default=None,
                    help="只扫描指定目录（可多次）；默认扫描 git 跟踪文件全量")
    ap.add_argument("--enforce-sql-secrets", action="store_true",
                    help="把 SQL token/secret 字面量命中也作为阻断（默认仅告警一周）")
    args = ap.parse_args(argv)

    if args.dir:
        rels = []
        for d in args.dir:
            root = os.path.join(REPO_ROOT, d)
            if os.path.isdir(root):
                rels.extend(walk_files(root))
            else:
                rels.append(d)
    else:
        rels = tracked_files()

    hits = scan(rels)
    sql_hits = [h for h in hits if h[2] == "SQL token/secret 明文"]
    plain_hits = [h for h in hits if h[2] != "SQL token/secret 明文"]
    if plain_hits:
        print("secrets-check 未通过（禁止把明文密钥合入任何分支）：")
        for rel, idx, desc, masked, snippet in plain_hits:
            print(f"  [{desc}] {rel}:{idx}  {masked}  | {snippet}")
        print(f"\n共 {len(plain_hits)} 处。修法：改为读环境变量或非入库配置"
              f"（见 scripts/obs_credentials.py）；确属模式/占位示例请加行内标记 `{ALLOW_MARK}`。")
        return 1
    if sql_hits:
        level = "FAIL" if args.enforce_sql_secrets else "WARN"
        print(f"secrets-check SQL 字面量检查（{level}）：")
        for rel, idx, desc, masked, _snippet in sql_hits:
            print(f"  [{desc}] {rel}:{idx}  {masked}")
        if args.enforce_sql_secrets:
            return 1
        print("（Issue #5993：先告警一周，后续以 --enforce-sql-secrets 阻断）")
    print(f"secrets-check: OK（{len(rels)} 个文件无明文密钥）")
    return 0


if __name__ == "__main__":
    sys.exit(main())