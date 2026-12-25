import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell" / "js"

_BANNED = re.compile(r"API\.(get|post|put|del|delete|patch)\(\s*['\"]/api/")


def test_no_double_prefixed_api_calls():
    hits = []
    for f in STATIC.rglob("*.js"):
        if "vendor" in f.parts:
            continue
        for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if _BANNED.search(line):
                hits.append(f"{f.relative_to(STATIC.parent.parent)}:{i}: {line.strip()[:100]}")
    assert not hits, "API.xxx('/api/...') 双前缀调用（BASE 已含 /api）:\n" + "\n".join(hits)
