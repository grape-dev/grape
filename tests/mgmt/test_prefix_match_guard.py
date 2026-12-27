from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ALLOW = {"src/kernel/mysql_compat.py"}

EXEMPT_NS_LIKE = {"ns + \":%\"": 2}
PATTERN = re.compile(r':%[%"]')

PATTERN_EMBEDDED = re.compile(r"LIKE\s+'\{[^}]*\}[^']*:%'", re.I)
EXEMPT_EMBEDDED = {"src/domains/mgmt/user/db.py": 2}


def test_no_like_prefix_with_provider_wildcard():
    hits = []
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel in ALLOW or "__pycache__" in p.parts:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if PATTERN.search(line):
                if any(sn in line for sn in EXEMPT_NS_LIKE):
                    continue
                hits.append(f"{rel}:{i} {line.strip()[:100]}")
    assert not hits, "又出现 LIKE 前缀通配（改用 substr(col,1,?)=?）：\n" + "\n".join(hits)


def test_substr_prefix_is_the_documented_way():
    registry = {
        "src/domains/mgmt/user/db.py": {
            "substr(repo_key, 1, ?)": 1,
        },
        "src/domains/insight/public/__init__.py": {
            "substr(repo_key, 1, ?)": 1,
        },
        "src/domains/mgmt/routes/grape_auth.py": {
            "substr(m.repo_key, 1, ?)": 2,
            "substr(repo_key, 1, ?)": 2,
        },
        "src/domains/mgmt/routes/settings.py": {
            "substr(repo_key, 1, ?)": 1,
        },
        "src/domains/runtime/onboarding.py": {
            "substr(`key`, 1, ?)": 1,
        },
    }
    problems = []
    for rel, needles in registry.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle, expected in needles.items():
            got = text.count(needle)
            if got != expected:
                problems.append(f"{rel}: {needle!r} 期望 {expected} 处，实际 {got} 处")
    assert not problems, (
        "前缀过滤点数量与登记表不符（回退成 LIKE 会少、新增点未登记会多）：\n" + "\n".join(problems)
    )


def test_no_embedded_like_prefix_with_interpolated_provider():
    hits = {}
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if "__pycache__" in p.parts:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if PATTERN_EMBEDDED.search(line):
                hits.setdefault(rel, []).append(f"{rel}:{i}")
    got = {k: len(v) for k, v in hits.items()}
    assert got == EXEMPT_EMBEDDED, (
        "内嵌 f-string 的前缀 LIKE 数量与豁免登记不符（新增点必须改用 substr(col,1,?)=?；"
        "若确需豁免，在此登记并写明只读/枚举来源的理由）：\n"
        + "\n".join(f"{k}: {v}" for k, v in hits.items())
    )
