from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SHELL = ROOT / "src/api/frontend/shell"
APPSRC = ROOT / "src/api/frontend/app/src"
SRC = ROOT / "src"

FRONTEND_ALLOW = {
    "src/api/frontend/shell/js/platform-icons.js": {"1", "2", "3", "4"},
    "src/api/frontend/app/src/lib/repo-provider.js": {"1", "2"},
    "src/api/frontend/shell/js/api.js": {"4"},
}

FRONTEND_RULES = [
    ("1", re.compile(r"\?\s*'github:'\s*:\s*'gitcode:'|\?\s*'gitcode:'\s*:\s*'github:'|'gitcode:'\s*\+")),
    ("2", re.compile(r"\?\s*'github\.com'\s*:\s*'gitcode\.com'")),
    ("3", re.compile(r"(startsWith|indexOf)\(\s*'github:'")),
    ("4", re.compile(r"\{\s*gitcode:\s*'")),
    ("6", re.compile(r"===\s*'github'\s*\?\s*'GitHub'|===\s*'gitcode'\s*\?\s*'GitCode'")),
    ("7", re.compile(r"bindings\s*(\|\|\s*\[\s*\])?\s*\.length\s*===?\s*0|\(\s*_?b(indings|u)?\.bindings\s*\|\|\s*\[\s*\]\s*\)\.length\s*===?\s*0")),
]

BACKEND_ALLOW: dict[str, set[str]] = {}
BACKEND_RULES = [
    ("5", re.compile(r"not in \(\s*\"gitcode\",\s*\"github\"\s*\)")),
]


def _iter_files(base: Path, suffixes):
    for p in base.rglob("*"):
        if p.is_file() and p.suffix in suffixes and "__pycache__" not in p.parts:
            yield p


def _scan(files, allow, rules):
    hits = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        allowed = allow.get(rel, set())
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            if line.strip().startswith("//") or line.strip().startswith("#"):
                continue
            for rid, pat in rules:
                if rid in allowed:
                    continue
                if pat.search(line):
                    hits.append(f"{rel}:{lineno} [{rid}] {line.strip()[:110]}")
    return hits


def test_no_binary_platform_dispatch_in_frontend():
    files = list(_iter_files(SHELL / "js", {".js"})) + list(_iter_files(APPSRC, {".js", ".vue"}))
    hits = _scan(files, FRONTEND_ALLOW, FRONTEND_RULES)
    assert not hits, "前端又出现平台二分写法（改用 platformLabel/platformHost/repoKeyOf）：\n" + "\n".join(hits)


def test_no_provider_whitelist_in_backend():
    files = [p for p in _iter_files(SRC, {".py"})
             if "/providers/" not in p.as_posix() and "/tests/" not in p.as_posix()]
    hits = _scan(files, BACKEND_ALLOW, BACKEND_RULES)
    assert not hits, "后端又出现平台白名单（改按平台卡在册判定）：\n" + "\n".join(hits)
