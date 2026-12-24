import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCAN_GLOBS = [
    ("docs/**/*.md",),
    ("src/**/*.py",),
    ("src/**/*.js",),
    ("src/**/*.vue",),
]
SKIP_PARTS = ("node_modules", "static-dist", "vendor", ".git")

SENSITIVE_KEY = re.compile(
    r"(?i)(api[_-]?token|bot[_-]?token|webhook[_-]?(?:token|secret)|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|password|passwd|secret[_-]?key)\b"
)
REALISH = re.compile(r"^[A-Za-z0-9_\-+/@]{16,}$")
PLACEHOLDER = re.compile(
    r"(?i)(<[^>]*>|CHANGE_ME|your[_-]|xxx|\.\.\.|\$\{|\{\{|os\.environ|getenv|"
    r"example|placeholder|dummy|test[_-]?token|mock|redacted|env\[|sample)"
)
KNOWN_PREFIX = re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_\-]{15,}|github_pat_[A-Za-z0-9_]{20,})")

KV = re.compile(r"(?P<key>[A-Za-z_][A-Za-z0-9_]*)[\"']?\s*[:=]\s*[\"'](?P<val>[^\"'\n]{8,})[\"']")


def _iter_files():
    for (glob,) in SCAN_GLOBS:
        for path in ROOT.glob(glob):
            if any(part in path.parts for part in SKIP_PARTS):
                continue
            yield path


def _violations(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("#", "//", "*")) and "password" not in line.lower():
            pass
        for m in KNOWN_PREFIX.finditer(line):
            hits.append((lineno, "已知凭据前缀", m.group(0)[:12] + "…"))
        for m in KV.finditer(line):
            key, val = m.group("key"), m.group("val")
            if not SENSITIVE_KEY.search(key):
                continue
            if PLACEHOLDER.search(val) or PLACEHOLDER.search(key):
                continue
            if re.fullmatch(r"[a-z0-9_]+", val):
                continue
            if REALISH.match(val):
                hits.append((lineno, f"疑似真实凭据（键 {key}）", val[:6] + "…"))
    return hits


def test_no_real_credentials_in_docs_or_src():
    offenders = []
    for path in _iter_files():
        for lineno, why, sample in _violations(path):
            offenders.append(f"{path.relative_to(ROOT)}:{lineno} {why} {sample}")
    assert not offenders, "发现疑似真实凭据：\n" + "\n".join(offenders[:20])
